# Package discovery pilot

Use hybrid for the next quality-focused experiment. Keep the current scheduler as the control and existing default pending replication. These are short diagnostics for [the discovery experiment](trainer-package-discovery.md). They do not establish a universal best partner, build or scheduler.

The initial hybrid targeted 40% evolution, 30% coverage, 20% packages and 10% refinement, with polish deferred during coverage. The subsequent quality-focused version targets 30%, 10%, 30% and 30% respectively and permits early refinement. Each version had a different seed and a simultaneous current control. Compare within each run. The change between runs cannot isolate the effect of the new allocation.

## Quality-focused follow-up, 30 minutes

Seed 137 used the revised hybrid and the same catalogue settings as seed 42. The top five count each skill and ascendancy combination once, retaining its highest verified fitness. Survival, kills and clear speed are simulated averages across those five builds. Apply the same measures to longer runs and re-evaluate finalists on fresh encounter seeds before publication.

| Measure | Current | Revised hybrid |
|---|---:|---:|
| Verified builds completed | 31 | 24 |
| Distinct skills | 26 | 12 |
| Skills reaching 40 / 50 / 60 fitness | 4 / 1 / 1 | 7 / 2 / 2 |
| Skills with at least 75% boss kills and 90% map survival | 1 | 3 |
| Best fitness | 70.47 | 70.83 |
| Top-five mean fitness | 50.24 | 53.96 |
| Top-five map survival | 73.42% | 88.20% |
| Top-five maps per hour | 17.08 | 18.16 |
| Top-five pinnacle kill rate | 99.16% | 98.00% |

| Revised hybrid finalist | Fitness | Map survival | Maps/h | Pinnacle kills |
|---|---:|---:|---:|---:|
| Tactician Armour Piercing Rounds | 70.83 | 96.3% | 26.1 | 100% |
| Invoker Arc | 60.59 | 96.3% | 19.5 | 100% |
| Disciple of Varashta Freezing Salvo | 48.35 | 96.0% | 18.8 | 100% |
| Pathfinder Acidic Concoction | 45.32 | 73.7% | 17.1 | 90% |
| Shaman Lightning Conduit | 44.73 | 78.7% | 9.3 | 100% |

The control winner was Shaman Skeletal Storm Mage at 70.47 with 100% map survival and 21 maps per hour. The top fitness difference of 0.36 is too small to treat as decisive. The better evidence for hybrid is the quality of the shortlist. In both comparisons hybrid found twice as many skills scoring 50 or higher. Only one full-catalogue seed tested each version. The next benchmark should repeat the revised version across seeds with the same thresholds and measure how long improvements persist.

The revised hybrid scheduled eight independent attempts, two coverage attempts, seven packages and ten refinements, including three cancellations at the deadline. Five packages survived and two changed. Seven attempts raised `mana_remnants_boss_collection`. Replay the relevant inventory examples with and without collection, recording source, cost, timing, missing witnesses and ranking impact. Leave the rule unverified until the evidence supports a change.

## Initial full catalogue, 30 minutes

Seed 42, 4,929 eligible skill and ascendancy pairs, three workers per policy, 40 requested tree iterations and an 800-episode ceiling. Both policies ran concurrently. The deadline ended both searches.

| Metric | Current | Hybrid |
|---|---:|---:|
| Completed and verifier-passing builds | 34 | 17 |
| Distinct skills | 27 | 15 |
| Skills with at least two hosts | 7 | 0 |
| Skills with any simulated pinnacle kill | 17 | 13 |
| Seconds to first build with any kill | 373.9 | 240.7 |
| Median best fitness per sampled skill | 17.16 | 19.51 |
| Peak fitness | 72.34 | 72.98 |
| Mean of the five best distinct skill and ascendancy pairs | 52.65 | 61.21 |

Hybrid finished half as many builds and covered 12 fewer skills. It reached a first kill 133.2 seconds earlier. On the seven skills both sampled, hybrid minus current was +30.26 for Armour Piercing Rounds, +2.67 for Cross Slash, +11.32 for Engage, −1.67 for Pounce, +13.70 for Rolling Magma, +0.64 for Skeletal Storm Mage and +7.00 for Whirling Slash. The paired median was +7.00. These skills were selected by the searches themselves. Neither this subset nor the difference between unpaired medians estimates a general uplift.

The hybrid log recorded 20 starts, including three cancellations at the cutoff with inferred inventories. Of the five completed package attempts, three kept the proposal and two changed it. The review found four questions in three completed attempts. Check `mana_remnants_boss_collection` on Invoker Arc and Ball Lightning. Replay Deadeye Rolling Magma for `frost_wall_multi_segment_overlap`, `frost_wall_overkill_trampletoe_herald_of_ash` and `projectile_chain_fork_off_destructible_objects`. Check presence and prerequisites first. None of these matches proves activation. The frozen control lacks equivalent discovery logs.

### How many strong builds were found in the same time?

Each skill counts once if any verified build passed the threshold. These are exploratory thresholds chosen after the pilot. They do not change fitness or publication rules.

| Minimum fitness | 20 | 30 | 40 | 50 | 60 | 70 |
|---|---:|---:|---:|---:|---:|---:|
| Current | 11 | 8 | 3 | 2 | 1 | 1 |
| Hybrid | 7 | 7 | 7 | 4 | 3 | 1 |

For a separate check, require at least 75% simulated pinnacle kills and 90% map survival on the same build. Hybrid found four distinct qualifying skills and current found two. Lowering survival to 80% gave five apiece. Repeat these thresholds unchanged on independent seeds before using them for a default decision.

## Six-skill diagnostic

Each cell shows seed 42 followed by seed 137. Each run completed 12 episodes with one worker and 12 requested tree iterations. The top five use the best verifier-passing fitness per distinct skill and ascendancy pair. Multiple passes polishing the same pair cannot fill five slots.

| Policy | Verified out of 12 | Skills sampled successfully | Peak | Top-five mean | Elapsed seconds |
|---|---|---|---|---|---|
| Current | 11 / 11 | 2 / 2 | 7.38 / 16.19 | −63.22 / −61.42 | 1968 / 2017 |
| Evolution | 10 / 10 | 2 / 2 | 56.99 / 50.69 | 23.78 / 19.64 | 2136 / 2209 |
| Coverage | 10 / 10 | 6 / 6 | 72.21 / 73.44 | 47.17 / 42.98 | 3057 / 3119 |
| Packages | 12 / 12 | 6 / 6 | 72.90 / 72.90 | 58.86 / 58.88 | 2366 / 2259 |
| Pilot hybrid | 11 / 11 | 6 / 6 | 72.19 / 73.47 | 57.32 / 46.07 | 3184 / 3389 |

The six families were Shield Wall, Sunder, Comet, Skeletal Sniper, Cast on Critical and Gas Arrow. The small-pool control spent the entire budget on Gas Arrow and Cast on Critical. The order of its sweep dominates the result. The table does not estimate how much better a given build became. At 1,800 seconds, packages had completed eight and nine builds respectively, with a kill in all six families on both seeds. Pilot hybrid completed five per seed, with a kill in four families on each.

Packages found Smith of Kitava with Shield Wall and Sunder on attempt ten on both seeds. Fitness varied from 24.51 to 51.25. Neither the control nor pilot hybrid found that exact pair within 12 attempts. Of the 24 package attempts, 15 retained the concept and nine changed it. Across the two seeds the review found leads in eight package, nine hybrid and twelve coverage attempts. Comet-related questions appeared on Cast on Critical as well as direct Comet builds. Separate trigger and self-cast contexts before researching movement or timing.

## Fixed-host rediscovery

The original trainer's six eligible Shield Wall partners with a one-handed mace and shield were Sunder, Earthshatter, Earthquake, Seismic Cry, Rolling Slam and Stampede in that order, with or without the bleed flag. The trainer can choose a different partner or replace it later. This establishes reachability of Sunder in the candidate list, without establishing equal reachability of every joint allocation.

Smith of Kitava with Shield Wall, seed 42, one worker per policy, 40 requested tree iterations and two attempts each. No player gear, passive allocation or imported build was provided. The skill and ascendancy were supplied. This answers whether each search can use the pair when given that opportunity. It cannot measure the probability of discovering that host in an unrestricted campaign.

| Search | Finish time (s) | Final partner | Fitness | Effective DPS | EHP | Maps/h | Pinnacle kills |
|---|---:|---|---:|---:|---:|---:|---:|
| Current 1 | 366 | Earthquake | 49.45 | 363,547 | 29,317 | 15.8 | 91.6% |
| Current 2 | 657 | Earthquake | 55.30 | 379,738 | 37,315 | 21.4 | 100% |
| Packages 1 | 342 | Sunder | 41.68 | 392,050 | 21,742 | 13.7 | 100% |
| Packages 2 | 567 | Earthquake | 50.94 | 336,101 | 21,959 | 16.8 | 100% |

At 567.94 seconds the guided search led by 1.49 points. At two attempts each it trailed by 4.36 points. The first Sunder screen lacked a paid witness on provisional links. The completed build passed with different links including Mana Leech. The second package proposed Earthshatter, then changed partner during training. Its 50.94 belongs to the descendant. Giving the Earthshatter proposal that score would hide the substitution.

The Sunder build had the highest effective DPS. The best current result had higher EHP and clear speed. Compare complete builds here. To isolate partner effects, hold tree and gear fixed and replay partner, links and joint changes separately. Guide scores from a browser optimisation of a supplied character have a different starting point and objective.

## Reproduction and limits

Follow the [PowerShell setup and paired commands](trainer-package-discovery.md#run-the-experiment). For the fixed host, use separate fresh output folders per experiment.

~~~powershell
foreach ($policy in "current","packages") {
    & $python scripts/benchmark_packages.py --root build/host-check --policy $policy --seed 42 --skills "Shield Wall" --ascendancy "Smith of Kitava" --iterations 40 --episodes 2
}
& $python scripts/compare_package_runs.py build/host-check --output build/host-check/comparison.json
& $python scripts/training_review.py build/host-check/packages-42 --db build/game-index/game.sqlite --output build/host-check/review.json
~~~

The pilot used frozen sources. The control was engine `5261cd50` with an explicit RNG seed and a compatibility argument for the harness. The candidate was frozen during implementation. Both used Preview `bc8bf09e0`, softcore endgame, hash seed 0, matching extracted inputs and economy, a legacy combo cache, no precomputed V2 cache and no previous winners. See each local manifest for fingerprints. The final working tree also includes empty-hand handling, reattempt and cancellation accounting, trade-off retention and reporting refinements. A fresh run tests the current code and may yield different results.

The runs shared a host with other jobs. Individual trials vary considerably in cost. A common elapsed window includes setup and finished builds only. The complete-run comparison allows slower policies to finish the same episode count in untimed experiments. Requested iteration settings do not guarantee identical work per build because the current tournament can use cheaper preliminary evaluations. A verifier pass establishes eligibility under the engine's checks. It does not prove every mechanic in the build.

Before promotion, repeat with isolated compute, more seeds, matched search depth, warm and cold caches, held-out families, export round trips and independent replay. Measure CPU and peak memory across the entire worker tree. Parent CPU counters alone are insufficient. Follow the [research handoff](discovery-to-coverage.md) for the resulting leads.
