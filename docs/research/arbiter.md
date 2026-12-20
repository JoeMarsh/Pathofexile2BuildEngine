# Regular Arbiter of Ash benchmark

This updates the Arbiter entry in the four-encounter endgame suite. It does not recalibrate Xesht, Olroth, the arena, the generic single-boss profile or the hardcore stress thresholds. The shared practice contract is `poe2_engine.pinnacle.arbiter_profile()`. Each phase cycles through its own rows. The interval runs from the start of one attack to the start of the next. Windup is measured from that start to impact. A safe zone inverts the usual direction of avoidance.

## Client and reference checks

The local Steam build was 27491293. Inspect the following columns with the same DAT reader and schema as the [local game index](local-game-index.md). No player supports, quality or skill gem levels apply to these monster skills. For the single-level stat sets use GemLevel 1.

- `WorldAreas` row `MapUberBoss_Monolith` is area level 74 in the client and Preview `src/Data/WorldAreas.lua`. [GGG's 0.5 notes](https://www.pathofexile.com/forum/view-thread/3932560) describe the move into the Fortress. [The wiki](https://www.poe2wiki.net/wiki/Arbiter) and a [1.0 guide](https://www.pathofexile2guide.com/arbiter-of-ash/) distinguish the level 74 quest fight from level 82 repeat attempts. Use two revives in softcore for the latter.
- `MonsterVarieties` records `DemonClawBoss` and `DemonClawBossStandalone` both have DamageMultiplier 450, LifeMultiplier 990 and AttackSpeed 2130. Their base damage spread in `MonsterTypes` is 20. `DefaultMonsterStats` at 74 and 82 lists MonsterLife 14,887 and 32,956, Damage 279.68 and 353.67. Level 82 lists Accuracy 2,114 and MoreElementalDamage 300. Base attack midpoint at 82 is 353.67 × 4.5. The 74 check is 279.68 × 4.5 ≈ 1,259, consistent with [PoE2DB](https://poe2db.tw/us/The_Arbiter_of_Ash).
- Base monster life times the variety multiplier is insufficient to reproduce encounter HP. [PoE2DB's area view](https://poe2db.tw/The_Burning_Monolith) gives 4,274,058 at level 74. The repeat benchmark uses **5,040,000 as an estimate** from [PoE Vault](https://www.poe-vault.com/poe2/guides/the-arbiter-of-ash-boss-guide). The guide includes older Uber information. Neither the HP estimate nor the server multiplier has been independently validated for 1.0 repeat kills. Preview does not supply a live boss action sequence.

| GrantedEffectStatSets ID | Local index row | Input used |
|---|---:|---|
| GSDemonClawBossFireballImpact | 4566 | BaseEffectiveness 4.5 |
| MPSDemonClawBossWingBombsMini | 2887 | BaseEffectiveness 4.5 |
| GSDemonClawBossFlameSeedDonutNuke | 4558 | BaseEffectiveness 200 |
| MPSDemonClawBossPulsingBall | 2905 | BaseEffectiveness 10. The 59 extra projectiles do not guarantee 60 contacts. |
| MASDemonClawBossDoubleSlash | 2008 | BaseMultiplier 2000, 120% per slash |
| GADemonClawBossDashSlashForward | 4580 | 130% attack |
| GADemonClawBossChasmSlam | 4606 | BaseMultiplier 10000, 200% attack and 30% conversion to fire |

The spell range uses `spell_minimum_base_fire_damage` and `spell_maximum_base_fire_damage` (1458, 1459). The midpoint of the level 74 reference spell is 114.42 per effectiveness unit. Extrapolating by the ratio of level damage entries is an approximation. The exact server spell scaling is unresolved. Chasm uses `active_skill_base_physical_damage_%_to_convert_to_fire`. Applying the level's +300% elemental adjustment to converted fire is provisional. Physical and fire portions share one damage roll, one deflection check and one hit against resources. Fire uses fire maximum hit when present. Uninfused attacks no longer randomly choose chaos.

## Footage and limits

- The [1.0 minion showcase at 00:24](https://www.youtube.com/watch?v=DC-3FuWkxV0&t=24s) displays 1,370,537 damage with roughly 68% red health left. At [about 00:33](https://www.youtube.com/watch?v=DC-3FuWkxV0&t=33s) the counter reads 2,958,071 with about 31% left. If continuous, both imply about 4.27 million life. That agrees with the quest-scale reference. Area level was not confirmed in these frames. Minions obscure attack boundaries.
- An older guide shows a [fire projectile at 00:40](https://www.youtube.com/watch?v=j4oWoE8s7QQ&t=40s) and [a marked area at 04:30](https://www.youtube.com/watch?v=j4oWoE8s7QQ&t=270s). These are qualitative shape checks only.
- The sources disagree on the transition at 50% or 55%. The benchmark uses 50% and four seconds of downtime. Move order, intervals, windups, radius, movement and attack contact counts are workload assumptions. The simulator uses its existing telegraph avoidance probability for safe zones. It does not simulate actual movement into the circle. This subset omits beam tracking, cold and chaos sphere infusions, repeated projectile overlaps and the opening damage taper. Treat the resulting fight as potentially optimistic.
- Track the unresolved observations in `arbiter_repeat_contact_timing`. No inferred player interaction, proc, damage multiplier, or extra attack uptime is authorized by this entry.

## Isolated sensitivity

For each seed-42 Smith of Kitava profile from the [spatial audit](wall-wave-audit.md), replay the same Preview boss stats, main gem, geometry, partner geometry, rotation multiplier and playstyle through `simulate_boss_encounter` with `profile="pinnacle_arbiter", runs=240, seed=1701`. The following measures scoring sensitivity, not agreement with gameplay.

| Profile | First attempt, v3.5 → v3.6 | Average TTK | Boss score |
|---|---|---|---|
| Shield Wall + Sunder | 84.6% → 99.6% | 23.02 → 18.60 s | 74.30 → 79.56 |
| Sunder solo | 65.8% → 100% | 24.78 → 18.43 s | 69.85 → 79.75 |

The large change in first-attempt success is a reason to validate attack exposure on more builds and repeat-fight recordings before interpreting the result as a kill prediction. The other three suite members are unchanged.

In a separate 20-run trace per profile (seed 1701), the scheduler reached Flame Seed twice for Wall + Sunder and zero times for solo Sunder. At 75% effective DPS it reached the move 40 and 37 times respectively. These counts include attempts that could be dodged. A fast phase transition can suppress a move entirely. Treat the attack order and resulting success rates as provisional until repeat-fight timing is measured.
