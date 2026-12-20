# Shield Wall and Sunder spatial audit

## Evidence and limits

The reference is the local 1.0 game index, `ShieldWallPlayer`, `SunderPlayer` and `SunderShockwavePlayer`, cross-checked against Preview `act_str.lua` and the descriptions for [Shield Wall](https://poe2db.tw/us/Shield_Wall) and [Sunder](https://poe2db.tw/us/Sunder). The [official 0.3.0 notes](https://www.pathofexile.com/forum/view-thread/3826682) specify the simultaneous player-triggered shatter and one hit per enemy. Current client fields and skill wording support the existing carryover for shattering. A single-target hit count has not been independently measured here.

| Component | What is known | Remaining uncertainty |
|---|---|---|
| Sunder wave | Five areas starting at 0.9 m, growing by 0.2 m. Conditional 1.1 m step. | Centre placement, timing and repeated hits. The 11.7 m base corridor is derived. A spacing modifier for aftershocks does not prove the wave's reach. |
| Shockwave | Up to seven origins per area. The secondary radius is 1.2 m and the skill targets other enemies. | Actual pack damage depends on landed hits, enemy survival and spacing. No unconditional secondary damage credit in training. |
| Shield Wall | Base length 7 m, duration 6 s, expansion interval 40 ms, limit two. Player destruction uses the slammed hit. Early enemy destruction has a separate penalty. | The 4 m and 1.4 m radii are explicit. The forward half-disc and proximity interpretation, 5 m arc curvature and 0.9 m segment spacing are approximations. |
| Paid pair | A place-and-break cycle requires both actions. Only one wall explosion per enemy per player-triggered wall. | Per-skill average hits approximate the spatial split. A solo wall depends on enemy contact and has no reliable incoming break frequency. |

The registry keeps the single-hit shatter and disproved multi-hit claim. `sunder_cascade_contact` and `shield_wall_blast_shape` are open research questions. Do not convert the performance of these heuristics into gameplay evidence.

## Paired scoring replay

Preview bc8bf09e0, Smith of Kitava, endgame. Use `scripts/benchmark_packages.py --root FRESH --policy packages --seed 42 --skills "Shield Wall" --ascendancy "Smith of Kitava" --iterations 40 --episodes 1`, then repeat with Sunder in another directory. Capture the inputs to `simulate_build_suite` for the selected profiles on each revision, including each revision's own map probes. Replay seeds 1000 through 1029 requesting 80 map and 80 boss trials per seed. Use the same seed for each pair. The adaptive short run alone can cross promotion thresholds and is unsuitable for comparing scores.

Each cell gives the v3.4 result followed by v3.5. Fitness combines the fixed PoB score with mean simulation score. DPS, equipment, tree and links were unchanged within each pair. These are two builds and a forced rotation control, not a leaderboard sample.

| Rotation | Maps/h | Deathless maps | Mapper | Boss | Combined sim | Fitness |
|---|---|---|---|---|---|---|
| Shield Wall + Sunder, auto | 17.87 → 19.34 | 75.6% → 73.6% | 62.44 → 65.44 | 77.43 → 77.37 | 47.77 → 46.45 | 48.88 → 48.15 |
| Same pair, forced combo on packs | 15.20 → 15.23 | 73.5% → 75.4% | 56.37 → 56.70 | 77.43 → 77.37 | 44.18 → 44.40 | 46.91 → 47.03 |
| Sunder solo | 13.91 → 13.93 | 63.0% → 62.8% | 51.54 → 51.60 | 75.48 → 75.48 | 32.87 → 32.27 | 41.48 → 41.14 |

Auto changed from Shield Wall to Sunder for packs. Boss DPS stayed at 392,050 for the pair and 492,913 for solo. Pair boss time moved from 19.45 to 19.50 seconds. Solo stayed at 20.19 seconds. These deltas describe the scoring model. Only gameplay measurements can establish accuracy.

## Training cost

On the Sunder episode, reloading the complete build for 33 primer support trials took 20.98 s. One full load followed by 32 skill updates took 2.99 s. All returned fields matched within 1e-8 absolute or relative numerical tolerance. The guarded optimizer reduced full evaluations from 140 to 108. Profiled episode elapsed time fell from 194.84 s to 176.03 s, with the same trial record apart from timing and timestamp. This is one paired measurement under varying machine load. Measure repeated mixed workloads before projecting an overnight gain.

Reuse is local to a single uninterrupted support scan. A change to the base gems, gear, tree, configuration or group metadata forces a reload. Granted groups and exports bypass reuse. A missing group witness or unsuccessful quick evaluation retries the full build.

## Shared contract

`skill_geometry.spatial_pattern` emits local metres relative to the aim direction. Each wave supplies forward offset and radius. Each wall segment supplies forward offset, lateral offset and expansion delay. `build_skill_geometry_preview(..., include_pattern=True)` supplies the expanded contract for practice profiles. The default catalogue stays compact. Regenerate the melee profiles when the contract changes.

The trainer integrates the union of the samples over a representative 3.2 m pack at 4.5 m. It preserves the simulator's existing mapping from area fraction to estimated enemies. This replaces the range clamp and automatic bonus per potential shockwave source. The pair weights footprints by linked hit size when both witnesses are available, leaving paid damage unchanged. The boss model limits ranged avoidance by the shorter required action. The solo map probe removes the boss's slammed and armour setup flags. This does not change the paid boss configuration.

Combat Lab resolves individual bodies, active wall segments and secondary hits. The training simulation remains statistical and does not replay every frame. Its coverage estimate assumes a fully formed wall. The practice cascade interval of four frames remains provisional. The spatial model is shared, while targeting, movement, randomness and encounter execution differ.

## T15 field checks

The standard scoring profile uses 50 packs of eight. The juiced profile uses 55 packs of nine before scenario modifiers. Both use 13 m base spacing. Density scenarios change the number of contacts. Neither profile tracks live enemies across contacts.

I inspected [T15 footage at 2:18:17](https://www.youtube.com/watch?v=sKiKsDrrXAs&t=8297s) and [five seconds later](https://www.youtube.com/watch?v=sKiKsDrrXAs&t=8302s). Hostile bars appear on multiple sides and are mixed with allies. The mapping benchmark's juiced Headland run has enemies approaching across [open ground at 00:32](https://www.youtube.com/watch?v=pLUKyfOz94Q&t=32s) and a different arrangement along [a boundary at 03:14](https://www.youtube.com/watch?v=pLUKyfOz94Q&t=194s). These frames cannot identify original spawn groups, absolute distances or a representative distribution of pack sizes. [Shield Wall gameplay](https://www.youtube.com/watch?v=Zbd0dWwJ93Y&t=5s) also lacks the isolated controls needed to validate its exact collision boundary.

Run `python scripts/spatial_pack_audit.py` with the existing offline Waystone benchmark installed. The report counts consecutive ordinary and magic contacts only. It compares a straight route with a 3.2 m lateral offset. It treats incoming travel as centre distance and ignores occlusion, movement and hitbox size. A contact means a nonzero intersected area, even a sliver. It does not imply a kill. The routes are synthetic.

| Sunder area multiplier | Standard aligned / 199 | Juiced aligned / 180 | Juiced offset / 180 | Mean additional juiced targets, aligned |
|---|---:|---:|---:|---:|
| 0.62 | 19 | 18 | 2 | 0.02 |
| 1.00 | 69 | 62 | 42 | 0.26 |
| 1.50 | 104 | 93 | 77 | 0.66 |

Before changing ranking, stratify runs by layout, waystone modifiers, tablets and events. Record first contact, active hostile count, party or minion exclusions, visible terrain, time to next contact and whether enemies from the first group remain. Use camera-scale references or known motion to bound distances. Fit on separate runs from the validation set. Compare time, kills and survival together. A model that credits an early hit on the next pack must carry remaining health forward, charge simultaneous incoming attacks and count drops, recovery and kills once.
