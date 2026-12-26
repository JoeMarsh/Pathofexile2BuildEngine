# Phase 4 Mechanics Ablation & Evidence Summary (Rules `v3.37`)

## Overview

Phase 4 evaluated all 48 live-wired experimental mechanics toggles (43 `unverified_hypothesis` rules plus 5 gated `unresolved` parts of partially verified rules, with `disproved` rules hard-blocked) in an isolated checkout against PoE2 `1.0.1` client data (Steam build `27643583`) and PoB2 Preview `1.0.1` (`e1ac162a4`).

| Stage | Scope | Builds Evaluated | Accepted (ON) | Passing Gates |
|---|---|---:|---:|---:|
| **Stage 4A** | Frozen `v3.35` cohort all-unverified sweep | 1,200 | 1,183 | 258 |
| **Stage 4B** | Isolated SC/HC training (400 SC + 120 HC episodes) | 295 unique | 294 | 30 |
| **Stage 4C** | Full-pipeline drop-one + add-one ablation + Top-15 confirmation (400 boss / 280 map runs) | 216 shortlisted (15 confirmed) | 216 | 216 |

No rule was promoted from ranking impact. Every candidate decision underwent adversarial second-auditor review separating fixed client values, trigger eligibility, activation frequency, realized benefit, and engine pricing correctness.

---

## 1. Settled Rulings Applied in Rules `v3.37` (28 -> 30 Verified, 1 -> 2 Disproved)

| Rule ID | `v3.36` -> `v3.37` | Level | Exact Scope & Basis |
|---|---|---|---|
| `herald_of_chayula_decay_any_attack` | `unverified_hypothesis` -> **`verified`** (`parts.decay = supported`) | `good` (`rate = 0.25`) | **Scoped strictly to non-Stealth `Ethereal Knives` at `0.25` volley share** (`3.75/15` knives, below `54%` of minimum observed `7` hits across 3 counted volleys `RSi_xSDDbNk`, `ggL6UQpM9uA`, `Zp-MRDAAv_A` and below the `5.7` shotgun overlap factor). Zero stat deltas in 1.0.1 (`27643583`). Stealth EK (`statSet=2`, `fakeHit`) yields `DecayOnHit = 0` and 0 rotation lift. `Whirling Blades` and all uncounted sustained attacks (`Ice Shards`, `Cyclone`, etc.) remain strictly excluded and unpaid. |
| `exposure_default_value` | `unverified_hypothesis` -> **`verified`** | `strong` | Official 1.0.0 notes + 1.0.1 `KeywordPopups#152` confirm `-30%` default Exposure (`-15%` on Unique bosses). Upstream PoB2 Preview 1.0.1 (PR `#3057`, `e1ac162a4`) matches `BASE 30` across `ConfigOptions`, `ModParser` (15/15 defaults), `CalcPerform`, and `ModCache`, with zero printed-value mismatches across all 1.0.1 Exposure sources. Uptime remains strictly gated under `exposure_support_ailment`. |
| `frost_wall_overkill_trampletoe_herald_of_ash` | `unverified_hypothesis` -> **`disproved`** | `against` | Explicit GGG Patch 0.2.0 removal naming both Herald of Ash and Trampletoe, with zero reversal through 1.0.1. 4/4 registry producers (`Frost Wall`, `Glacial Bolt`, `Frozen Locus`, `Grim Pillars`) confirmed `ActiveSkillType = 'IceCrystal'` in build `27643583`. `counts_as_killing_blow = false`, `verification_questions = []`; permanently hard-blocked at Tier 3 even in exploratory sweeps. |
| `withering_presence_boss_contact` | Stays `unverified_hypothesis`; **`parts.stacks_end_alone` -> `supported`** | `weak` | 1.0.1 `WitheringPresencePlayer` (`SS#563`, `6.0s` base duration, `+1.0s` Q20), `BuffDefinitions#499` (`MergeMode = 1` per-stack timers), `KeywordPopups#105` (`5%` increased all DoT taken, max 10 stacks), and 3 patch 1.0 expiry films (`tL9KoTGJaGE`, `bbewSnAgtwk`, `rN4c5sxbO0g`) confirm independent stack expiry (0 official score change). `ranged_contact` remains `unresolved` and unpaid (0/37 affected Phase 4 builds were melee/short-reach; 5 unseen pinnacle players gave LCB `0.30`). |

### Live Presence Exposure Bug Fixed in `v3.37`
- **`Fury of the King` Presence Exposure (`boss_states.py`, `pob_runtime.py`, `lua/engine_bridge.lua`):** `Fury of the King` (`Mods[9666]` — *"Enemies in your Presence have Exposure"*) previously granted free Exposure to ranged builds at `enemyDistance = 35` because `distance_for_presence()` checked only `Turning of the Seasons`. The bridge now exports `presenceExposes` from active `EnemyModifier` entries gated on `EnemyInPresence`, placing ranged/minion builds outside `presence_radius` (matching `Turning of the Seasons`) while keeping melee/close-range `boss_in_presence` builds inside Presence.

---

## 2. Top Audited Unverified Rules Kept Unpaid (Defects & Remaining Tests)

Across Batches 1–3, **none** of the ten highest-impact unverified rules qualified for official promotion. In multiple cases, a large share of the measured Phase 4 ablation lift came from unpatched engine/bridge defects that surfaced when the experimental toggles were opened.

| Rank | Rule ID / Open Part | Max Drop | Median Drop | Pushed `>=50` | Builds Affected | Why It Stays Unpaid & Exact Next Test |
|---:|---|---:|---:|---:|---:|---|
| **1** | `conditional_totem_placement_budget/spell_totem` | `+52.67` | `+33.53` | 1 *(3 collapses)* | 3 | **Code defect:** `totem_placement.py:40` hardcodes `Ancestral Warrior Totem`, giving `Spell Totem` 100% DPS, 0 placement deduction, and 1x Mana when `count > 1`. **Missing evidence:** 0 filmed 1.0/1.0.1 `Spell Totem` boss fights. **Next:** Generalize `totem_placement.price()` for `Spell Totem` (without AWT `0.5` pause), then count 3 independent 1.0.1 `Spell Totem + Ancestral Bond` boss fights. |
| **2** | `trinity_affinity_balance/above_one_element` | `+15.34` | `+2.77` | 9 | 63–67 | **Code defect:** `engine_bridge.lua:3105-3110` reads post-resist `Min/Max` (baked-in `24/0/12` resists) instead of pre-resist `StoredHitMin/Max`, fabricating multi-element credit; `TRINITY_GAIN=13` is hardcoded. **Missing evidence:** pre- vs post-resist order, `floor(total/30)` vs per-gauge floor, and `Painter's Servant` 3-arc roll independence (23/67 builds). **Next:** Fix bridge `StoredHitMin/Max`, then run the 3 short in-game checks. |
| **3** | `perfect_timing_release/perfect_strike` | `+26.20` | `+12.39` | 6 | 11 | 1.0.1 `PerfectStrikePlayer` (`300 ms` base / `195 ms` w/ WoO II, no quality window scaling, 3.74x–5.42x timed/plain ratio) is confirmed, but **0 patch 1.0/1.0.1 boss films** exist (all 23/27 counted uses are pre-1.0) and `rate_of_uses` is open. **Next:** Count `>=20` boss releases across `>=2` patch 1.0/1.0.1 players (hit rate, aborted channels, WoO II, inter-release cadence). |
| **4** | `exposure_support_ailment/own_ailment_uptime` | `+12.78` | `+1.94` | 6 | 34–51 | **Three stacked defects:** 0/51 builds link Exposure Support to main skill; 20/51 use `Flame Wall` (`fakeHit`, `avgDmg = 0`) which gets `100%` Ignite via 8s Flammability spam despite non-hit burning; `boss_states.py:64` uses full-spam `w.speed` on utility/partner skills (`Orb of Storms` max 6 bolts/orb); `utility_upkeep` bills 0 Mana (321–428 Mana/cast). **Next:** Fix all 3 defects, run a 2-min `Flame Wall + Fire Exposure` in-game test, and verify already-ailmented refresh on hitting carriers. |
| **5** | `withering_presence_boss_contact/ranged_contact` | `+10.95` | `+3.09` | 6 | 37 | 100% of affected builds (37/37, incl. 3 Shaman `Turning of the Seasons` builds) are ranged. Second-auditor count of 5 unseen pinnacle players refuted `0.62` (mean `0.52`, 90% LCB `0.30`, 0 crossbow films), and the binary gate overpays 100% contact. **Next:** Parked; needs `>=10` unseen pinnacle players (incl. crossbows) with LCB `>=0.62` plus fractional-contact code. |
| **6** | `mirage_deadeye_uptime_credit` | `+14.94` | `+2.91` | 2 | 30 | **Disproved model:** `scoring.py:194` flat `1.25x` main-skill multiplier pays `+25%` even on an empty Mirage group, applies to map packs, and overpays `Rapid Shot + Shockburst Shards` (~18x) and `Spiral Volley` w/ 3 Frenzy (~15x). Also 6 Crossbow `*AmmoPlayer` gems lack `MirageArcherCanUse`. **Next:** Replace with additive boss-only socketed secondary-skill Mirage DPS, run 5s in-game Crossbow socket check, and count `>=3` boss spawns on 1.0.1 film. |
| **7** | `sunder_cascade_contact` | `+13.60` | `+7.09` | 4 | 8 | Lone-boss shockwave self-hit and `research_search.py`'s even-spacing override are disproved. 100% of lift comes from map-pack shockwave kills, with **0 unconfounded 1.0 pack counts**, while `SHOCKWAVE_DAMAGE = 0.4` overstates Preview `statSet=2` (`0.28–0.295x` bare due to Armour, 0 Melee scaling). **Next:** Remove stale even-spacing branch, count clean unconfounded 1.0.1 pack shockwave kills, and verify Melee scaling on Shockwave. |
| **8** | `lightning_rod_chain_burst` | `+21.28` | `+9.76` | 0 | 5 | **Four pricer defects:** `GroupWitness` omits `chainCount` so `ProxyActor.chains` is always 0 (hardcoded `2.0` bursts/shot fallback); `compute_spatial_overlap` assumes 10/10 rods hit moving bosses; 100 ms LA burst delay override is ignored; multi-projectile placement & landing bursts are unmodeled. Campaign 3-player LCB is `0.40` bursts/shot (`+0.0` endgame lift). **Next:** Fix pricer defects and count 1 Mirage-free 1.0.1 endgame boss clip (`>=10` shots). |
| **9** | `incendiary_shot_heat_supply` | `+14.95` | `+6.53` | 1 | 6 | **Code defect:** `verifier.py:746` grants free 100%-shot `2.0x` Ignite while `rotation_optimizer.py:1196` only bills 1 Rapid Shot bolt per 4.0s (not 5 bolts + switch + reload + same-weapon-set Heat ledger). `1 Heat/bolt` is absent from client tables and the sole sustained 1.0 boss fight (`sAtE28mheuk`) heated `0/14` shots. **Next:** Confirm 4-vs-5 bolt Heat threshold, count `>=2` sustained 1.0.1 boss fights (`>=5` shots), and build a dedicated Heat-budgeted pricer. |
| **10** | `leech_outlives_its_target` | `+6.39` | `+1.35` | 0 *(+5.32 / +4.01 on top-3 Eviscerate at 400/280; up to +9.21 saved)* | 16 | Strong 1.0.1 client support (`KeywordPopups` + `Stats#29465/29468` non-instant Blood Loss Leech on Killing Blow) and clean conservative engine/C-kernel `_RunningLeech` (0 overkill credit), **but** no written GGG ruling confirms normal-hit post-kill duration and the sole 1.0 clip (`FnsUk4cGOmA`) spans only `0.30s` to full life without ruling out an off-screen enemy. **Next:** 1 clean 2s low-life (`<60%` HP) isolated last-kill clip in 1.0/1.0.1 showing full `~1.0s` smooth climb. |
| **11** | `charged_mark_shocked_ground` | `+8.15` | `+0.37` | 0 | 26 | Ground creation, instant exit expiry, and global Shock Magnitude scaling (`44%` across 3 patch 1.0 bow films) are supported (Preview caveat: main-skill-local Shock Magnitude supports apply to `OnShockedGround`), but **0 filmed 1.0 boss fights** use `Sniper's Mark + Charged Mark` without Freeze pinning. **Next:** Count 1–3 clean unpinned `Sniper's Mark + Charged Mark` boss clips and check local vs global Shock Magnitude. |

---

## 3. Remaining Active Mid-Impact Queue (Ranks #12–#23)

Deferred behind fixes and tests for Ranks #1–#11 (excluding Rank #18 `herald_of_chayula_decay_any_attack`, now verified for Ethereal Knives only and scope-guarded against uncounted sustained attacks):

- **#12** `alchemists_boon_passive_charge_income` (`+10.64` max, 3 builds, coupled to #5/#6)
- **#13** `infusion_remnant_supply_rates` (`+9.14` max, 5 builds, 2 pushed `>=50`)
- **#14** `blink_roll_availability` (`+3.10` max, `+0.81` med, 63 builds, 2 pushed `>=50`)
- **#15** `teleport_strike_map_travel` (`+2.59` max, `+1.66` med, 14 builds; top-15 `#1` single-rule carry)
- **#16** `own_parts_at_once` (`+11.04` max, 3 builds)
- **#17** `waystone_adjacent_pack_exposure` (`+3.05` max, `+0.29` med, 86 builds, 2 pushed `>=50`)
- **#19** `army_draws_pack_attacks` (`+7.82` max, 11 builds)
- **#20** `fire_spell_on_hit_trigger_credit` (`+7.38` max, 3 builds)
- **#21** `mirage_archer_uptime_credit` (`+6.54` max, 2 builds)
- **#22** `combat_frenzy_supply` (`+5.48` max, 1 build)
- **#23** `dart_traps_on_hazards/rearm` (`+3.00` max, 3 builds)

---

## 4. Deprioritized Small-Delta & Zero-Hit Log

### Small-Delta Rules (`max_drop < 2.0` pts, 0 pushed `>=50`, 0 structural collapses)

| Rule ID | Max Drop | Median Drop | Ablated Builds Affected | Total Seen (4A+4B) |
|---|---:|---:|---:|---:|
| `critical_weakness_from_mark` | `+1.72` | `+1.72` | 1 | 1 |
| `earthshatter_warcry_shatter` | `+1.51` | `+1.51` | 1 | 2 |
| `mana_remnants_boss_collection` | `+0.89` | `+0.89` | 1 | 76 |
| `elemental_discharge` | `+0.00` | `+0.00` | 0 | 898 |
| `ghost_dance_shroud_recovery` | `+0.00` | `+0.00` | 0 | 52 |
| `ignited_ground_gas_explosion` | `+0.00` | `+0.00` | 0 | 12 |
| `armour_between_consumptions` | `+0.00` | `+0.00` | 0 | 8 |
| `temporal_chains_slow` | `+0.00` | `+0.00` | 0 | 2 |
| `shield_wall_blast_shape` | `-0.05` | `-0.06` | 2 | 29 |

### Zero-Hit Wired Rules in Stages 4A + 4B (16 of 48 Toggles)

`blazing_vortex_copies`, `frost_wall_explicit_crystal_destroyer`, `frost_wall_friendly_hit_herald_of_chayula_decay`, `frozen_locus_breaking_hit`, `hollow_focus_bell_strike`, `hollow_focus_cull_and_boneshatter_boss_proxy`, `item_granted_main_skill`, `living_bomb_fire_pickup`, `living_bomb_friendly_object_attachment`, `molten_forge_anvil_strike`, `projectile_chain_fork_off_destructible_objects`, `shard_scavenger_reload_lift`, `shield_wall_slam_shatter/totem_slam`, `siphon_fire_pickup`, `snap_ailment_supply`, `tempest_bell_elemental_sundering_ailment_proxy`.
