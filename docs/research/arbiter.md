# Regular Arbiter of Ash benchmark

The Arbiter of Ash is the top rung of the [boss ladder](boss-ladder.md), which replaced the four-encounter suite in v3.9. This page covers only this fight. The rule that a retry meets a boss with full life applies to every boss. The shared practice contract is `poe2_engine.pinnacle.arbiter_profile()`. The simulator picks at random among the attacks of the phase that are off cooldown, with the client's cooldowns and animation lengths ([how a boss chooses](boss-ladder.md#how-a-boss-chooses-its-next-attack)). The contract still lists each phase as a cycle for practice. Its interval runs from the start of one attack to the start of the next. Windup is measured from that start to impact. A safe zone inverts the usual direction of avoidance.

## Client and reference checks

The local Steam build was 27643583 (PoE2 1.0.1; previously 27491293). Inspect the following columns with the same DAT reader and schema as the [local game index](local-game-index.md). No player supports, quality or skill gem levels apply to these monster skills. For the single-level stat sets use GemLevel 1.

- `WorldAreas` row `MapUberBoss_Monolith` is area level 74 in the client and Preview `src/Data/WorldAreas.lua`. [GGG's 0.5 notes](https://www.pathofexile.com/forum/view-thread/3932560) describe the move into the Fortress. [The wiki](https://www.poe2wiki.net/wiki/Arbiter) and a [1.0 guide](https://www.pathofexile2guide.com/arbiter-of-ash/) distinguish the level 74 quest fight from level 82 repeat attempts. Use two revives in softcore for the latter.
- `MonsterVarieties` records `DemonClawBoss` and `DemonClawBossStandalone` both have DamageMultiplier 450, LifeMultiplier 990 and AttackSpeed 2130. Their base damage spread in `MonsterTypes` is 20. `DefaultMonsterStats` at 74 and 82 lists MonsterLife 14,887 and 32,956, Damage 279.68 and 353.67. Level 82 lists Accuracy 2,114 and MoreElementalDamage 300. Base attack midpoint at 82 is 353.67 × 4.5. The 74 check is 279.68 × 4.5 ≈ 1,259, consistent with [PoE2DB](https://poe2db.tw/us/The_Arbiter_of_Ash).
- Base monster life times the variety multiplier is insufficient to reproduce encounter HP. [PoE2DB's area view](https://poe2db.tw/The_Burning_Monolith) gives 4,274,058 at level 74. The repeat benchmark uses **9,400,000**, read from two 1.0.0 repeat fights (see below). Scaling the level 74 value by the client's MonsterLife ratio gives 9,461,668, inside the reading error. The 5,040,000 used before v3.8 came from [a guide](https://www.poe-vault.com/poe2/guides/the-arbiter-of-ash-boss-guide) with older information. Preview does not supply a live boss action sequence.

| GrantedEffectStatSets ID | Local index row (1.0.1) | Input used |
|---|---:|---|
| GSDemonClawBossFireballImpact | 4571 | BaseEffectiveness 4.5 |
| MPSDemonClawBossWingBombsMini | 2892 | BaseEffectiveness 4.5 |
| GSDemonClawBossFlameSeedDonutNuke | 4563 | BaseEffectiveness 200 |
| MPSDemonClawBossPulsingBall | 2910 | BaseEffectiveness 10. The 59 extra projectiles do not guarantee 60 contacts. |
| MASDemonClawBossDoubleSlash | 2011 | BaseMultiplier 2000, 120% per slash |
| GSDemonClawBossBulletHellDamageHigh | 4574 | BaseEffectiveness 200, cooldown 90 s on its spawner. Matches the corridor outside its safe lane. |
| GADemonClawBossDashSlashForward | 4585 | 130% attack |
| GADemonClawBossChasmSlam | 4611 | BaseMultiplier 10000, 200% attack and 30% conversion to fire |

The spell range uses `spell_minimum_base_fire_damage` and `spell_maximum_base_fire_damage` (1458, 1459). The midpoint of the level 74 reference spell is 114.42 per effectiveness unit. Extrapolating by the ratio of level damage entries is an approximation. The exact server spell scaling is unresolved. Chasm uses `active_skill_base_physical_damage_%_to_convert_to_fire`. Applying the level's +300% elemental adjustment to converted fire is provisional. Physical and fire portions share one damage roll, one deflection check and one hit against resources. Fire uses fire maximum hit when present. Uninfused attacks no longer randomly choose chaos.

## Footage and limits

- The [1.0 minion showcase at 00:24](https://www.youtube.com/watch?v=DC-3FuWkxV0&t=24s) displays 1,370,537 damage with roughly 68% red health left. At [about 00:33](https://www.youtube.com/watch?v=DC-3FuWkxV0&t=33s) the counter reads 2,958,071 with about 31% left. If continuous, both imply about 4.27 million life. That agrees with the quest-scale reference. Area level was not confirmed in these frames. Minions obscure attack boundaries.
- An older guide shows a [fire projectile at 00:40](https://www.youtube.com/watch?v=j4oWoE8s7QQ&t=40s) and [a marked area at 04:30](https://www.youtube.com/watch?v=j4oWoE8s7QQ&t=270s). These are qualitative shape checks only.
- The sources disagree on the transition at 50% or 55%. Four of six kills locked the bar at 35 to 38%, and [GGG lowered the threshold in 0.4.0](https://www.pathofexile.com/forum/view-thread/3883495) without a number. The benchmark uses 37%. The odds of each attack, radius, movement and contact counts are workload assumptions. This subset omits beam tracking after the opening, cold and chaos sphere infusions, repeated projectile overlaps and the opening damage taper.
- Track the unresolved observations in `arbiter_repeat_contact_timing`. No inferred player interaction, proc, damage multiplier, or extra attack uptime is authorized by this entry.

## The fight on 1.0.0 footage

Seven attempts in six videos, watched on 2026-12-21. The first four are the level 74 quest fight. The last two are repeat fights, identified by their life.

| Video | Fight | Notes |
|---|---|---|
| [rxMQe9xnobA](https://www.youtube.com/watch?v=rxMQe9xnobA&t=85s) | 1:25 to 2:44 | Quest. Defences visible, readable life and damage |
| [gtU3jgn_Ex4](https://www.youtube.com/watch?v=gtU3jgn_Ex4&t=65s) | 1:05 to 2:04 | Quest. Corridor during the phase change |
| [nghu2yVisXM](https://www.youtube.com/watch?v=nghu2yVisXM&t=9s) | 0:09 to 1:40 | Quest. Corridor and seed chain in phase 1 |
| [FBmX71wXmn0](https://www.youtube.com/watch?v=FBmX71wXmn0&t=27s) | 0:27 to 2:30 | Quest. Death, then a kill on the retry |
| [np-SpxllS0c](https://www.youtube.com/watch?v=np-SpxllS0c&t=10s) | 0:10 to 0:34 | Repeat |
| [og-6SiNDKxo](https://www.youtube.com/watch?v=og-6SiNDKxo) | 0:00 to 0:37 | Repeat |

| What was seen | Measured | Used in the benchmark |
|---|---|---|
| Repeat life | 9.39 to 9.41 million, 4 readings | 9,400,000 |
| Life refills to full at the phase change | 6 of 6 kills. One boss reached 0.5% first and did not die | Damage past the threshold is lost. A kill needs 15.3 million |
| Last damage to full life | 9.6, 9.7, 10.0, 11.2 and 15.9 s | 10 s |
| Fire beam as the first move | 7 of 7, 2.9 to 4.1 s | 3.5 s. Measured 3,035 post-mitigation life loss at level 74 (3,838 at Lv82); de-mitigated at capped 75% Fire Res -> 15,352 raw Fire (v3.39) |
| Single flame seed, ring to detonation | 3.2 to 4.0 s, two of them 5.1 s apart | 3.5 s, then 5.1 s to the next move |
| Fire corridor, one safe lane that swaps | 3 of 7 attempts, 7.2 to 8.5 s after the beam started. 9, 9 and 12 pulses 1.80 s apart. No boss damage for 21 to 25 s | Chance 3/7 at 7.7 s, 9 pulses, 22 s |
| Flame seed chain | 6 rings 2.10 s apart. 23.1 s after a corridor began in both fights still in phase 1. Otherwise in 2 of 4 phase changes | Same |
| Boss out of reach in phase 2 | 11, 14.3 and 15.3 s in all three phase 2s longer than 15 s | Once, 13.5 s, starting within 12 s |
| Boss life after a death | Back to 100%, once | Every retry starts at full life |

The full-life retry also follows [GGG's 0.2.0 notes](https://www.pathofexile.com/forum/view-thread/3740562), which change boss respawns so that "you must still kill the boss from full life". One position check covers a whole corridor or chain. A failed check is one hit of 28,938 fire before mitigation, also while the boss is immune. In the videos one of seven such patterns was failed. Uploaded kills are a biased sample, so the avoidance chance was not fitted to them.

Limits. The repeat fights were 24 and 37 seconds long and showed neither pattern, so the chances come from the quest fight. Sword contacts and beam damage could not be measured. The 120 second limit is a benchmark rule and not a game rule. With 15.3 million life to remove, weaker builds now time out where the game would let them continue.

## Effect of v3.8 on saved builds

Eight saved trainer builds replayed with their exact loadouts, softcore, 120 Arbiter fights each. Life, damage and map results are identical in both versions.

| Build | Damage per second | Arbiter kills, v3.7 | Arbiter kills, v3.8 | Kill time, v3.7 | Kill time, v3.8 |
|---|---|---|---|---|---|
| Oracle Maul | 588,896 | 100% | 83% | 11 s | 66 s |
| Assassin Poison Trap | 399,507 | 100% | 58% | 18 s | 77 s |
| Assassin Skeletal Brute | 267,077 | 100% | 90% | 24 s | 97 s |
| Smith of Kitava Shield Wall | 143,224 | 98% | 0% | 53 s | over 120 s |
| Stormweaver Comet, one button | 121,586 | 100% | 0% | 53 s | over 120 s |
| Stormweaver Comet | 118,819 | 100% | 0% | 55 s | over 120 s |
| Amazon Glacial Lance | 60,004 | 84% | 0% | 117 s | over 120 s |
| Infernalist Summon Infernal Hound | 55,525 | 100% | 0% | 101 s | over 120 s |

Those results used v3.8, a limit of 120 seconds and the hits listed above. Since v3.9 all hits except the measured beam are 35% lower (client modifier `MonsterUnique5`, not yet confirmed by a landed hit), the limit is 300 seconds, and losing here no longer disqualifies a build. In v3.8 the five builds at 0% ran out of time and could not qualify. The other bosses change only for builds that die and retry, because a retry now starts at full life.

Results priced under an earlier version cannot be compared with later ones and need repricing. The Combat Lab reads the same contract. It draws the corridor lane as a circle level with the player because the lane geometry was not measured.

## Isolated sensitivity of the v3.6 model

This table predates the measured life, refill and arena attacks in v3.8. Keep it as history.

For each seed-42 Smith of Kitava profile from the [spatial audit](wall-wave-audit.md), replay the same Preview boss stats, main gem, geometry, partner geometry, rotation multiplier and playstyle through `simulate_boss_encounter` with `profile="pinnacle_arbiter", runs=240, seed=1701`. The following measures scoring sensitivity, not agreement with gameplay.

| Profile | First attempt, v3.5 → v3.6 | Average TTK | Boss score |
|---|---|---|---|
| Shield Wall + Sunder | 84.6% → 99.6% | 23.02 → 18.60 s | 74.30 → 79.56 |
| Sunder solo | 65.8% → 100% | 24.78 → 18.43 s | 69.85 → 79.75 |

The large change in first-attempt success is a reason to validate attack exposure on more builds and repeat-fight recordings before interpreting the result as a kill prediction. The other three suite members are unchanged.

In a separate 20-run trace per profile (seed 1701), the scheduler reached Flame Seed twice for Wall + Sunder and zero times for solo Sunder. At 75% effective DPS it reached the move 40 and 37 times respectively. These counts include attempts that could be dodged. A fast phase transition can suppress a move entirely. Treat the attack order and resulting success rates as provisional until repeat-fight timing is measured.
