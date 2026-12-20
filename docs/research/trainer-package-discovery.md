# Trainer discovery using complementary mechanics

The audit used engine `5261cd50`, Preview `bc8bf09e0` and the local PoE2 1.0 index. The experimental policies now have an opt-in implementation. The existing scheduler remains the default. The [handoff to full coverage research](discovery-to-coverage.md) describes who investigates each result, how to reproduce it and when to rerun a campaign.

See the [measured pilot results and limits](package-benchmark.md) before selecting a policy.

## Run the experiment

From a checkout with extracted game data and the local Preview, use a fresh experiment partition. All policies append observations next to the target archive. The default CLI uses the usual archive for `current`. The experimental CLI archives, feedback, exports and logs are separate by policy, playstyle, tier and button mode. The benchmark script instead requires an unused directory per seed and policy. Leave publishing disabled.

~~~powershell
$env:PYTHONPATH = "$PWD/src;$PWD/scripts"
$env:POE2_POB_ROOT = "$PWD/vendor/PathOfBuilding-PoE2"
$env:PYTHONHASHSEED = "0"
$env:POE2_WORKER_PRIORITY = "low"
$python = ".venv/Scripts/python.exe"
& $python -m poe2_engine.cli train --search-policy hybrid --discovery-only --budget endgame --playstyle softcore --search-seed 42
& $python -m poe2_engine.cli train --search-policy hybrid --budget endgame --playstyle softcore --search-seed 42 --workers 3 --episodes 100
& $python scripts/training_review.py data/cache/experiments/hybrid/softcore/map_elites_endgame --output build/review.json
~~~

Inspect the start record before a long run. It contains input hashes for the audited mechanism cache, generation cost, eligible arms, candidate counts and reasons for skipped interactions. Missing or stale V2 data cannot supply precomputed packages in guided mode. The live generator, granted sources, available legacy proposals and eligible harvested concepts can still supply trials. An old winner must earn its score again. Use `discover-mechanisms` on a separate matching cache for expensive item and keystone mining. The preview can enumerate proposals without invoking the full PoB worker search. A preview is no substitute for training.

### Paired benchmark

~~~powershell
$root = "build/discovery-paired"
foreach ($seed in 42,137) {
    foreach ($policy in "current","evolution","coverage","packages","hybrid") {
        & $python scripts/benchmark_packages.py --root $root --policy $policy --seed $seed
        if ($LASTEXITCODE) { throw "Inspect the failed trial before comparing policies" }
    }
}
& $python scripts/compare_package_runs.py $root --output "$root/comparison.json"
~~~

The six-family screen uses twelve episodes with twelve tree iterations per seed. It exercises the small-pool scheduler. Repeat on a new root with `--skills=` for the full patch, `--workers 3 --iterations 40 --episodes 800 --seconds 1800` for a time-boxed tournament. Use longer runs and rotate execution order before a release decision. The scheduling seed controls proposals and task RNG. Worker completion order and time-dependent quotas can still change the search. Do not use wall time alone to infer quality. The comparator reports the common elapsed window per seed, whole-run results, shared-family deltas and missing coverage. An empty shared set cannot establish that one policy produces better versions of the same builds.

| Policy | Behaviour |
|---|---|
| current | Existing seeded scheduler with the selected inputs |
| evolution | Existing scheduler with blueprint injection disabled. It retains engine priors, mutation and legality checks |
| coverage | Prefer different viable hosts across the catalogue, then independent exploration |
| packages | Try distinct eligible concept IDs, then independent exploration |
| hybrid | Balance worker time across evolution, coverage, packages and refinement. Strong candidates can receive polish while other skills remain untried |

The two-host target is capped at available hosts. Failed trials leave a deficit. A finite budget can end with unresolved deficits. The controller persists parents, concept attempts, a small frontier of trade-offs and elapsed costs in the experiment archive. Search terms, suggested optional utilities and provisional resource limits are hints. The final enabled skill groups and paid replay determine what survived. The pre-tree partner screen currently supports witnessed shatter and proxy interactions. Other families continue through ordinary verification. The current strict one-button archive remains separate.

## Decision

Keep the tournament, mutation, crossover and an independent route for unexpected discoveries. Extend the existing mechanism composer to propose legal combinations of damage, defence, sustain and utility. Let a skill, item, ascendancy node, passive, defence or interaction start the search. A single component may serve several roles. Use package fit to decide what to try. Only measure an outcome on the resulting character.

This can improve early coverage and still lose to evolution. A weak component might need two other components to work. A cheap defence can free an equipment slot for damage. A text index may miss a granted skill. Hard pruning on affinity, individual lift or missing annotations would lose those builds. Preserve viable partial combinations, unusual hosts and an independent search budget.

## What the audit found

| Existing code under src/poe2_engine | Reuse | Gap to address |
|---|---|---|
| [mechanic_primitives.py](../../src/poe2_engine/mechanic_primitives.py), [verified_interactions.json](../../src/poe2_engine/verified_interactions.json) | Extracted objects, payoffs, state edges, evidence IDs, pricing constraints and verification questions | A primitive identifies a possibility. Eligibility, activation rate and realised benefit need separate evidence. The registry covers specific claims, not the entire game. |
| [synergy.py](../../src/poe2_engine/synergy.py), skill_profiles.py, granted_synergies.py, combo_discovery.py | Producer and consumer matching, effective tags, weapon requirements, granted sources and legacy proposals | A tag or skill pairing cannot establish a working rotation. Keep links back to actual providers, including passive nodes and items. |
| [mechanism_engine.py](../../src/poe2_engine/mechanism_engine.py) | MechanismBrick, ResourceFootprint, ComposedBuildSeed, compatibility checks, subset comparisons, PoB probes and feedback | Composition starts from up to 56 offence bricks, adds at most one utility and one defence brick, then requests up to three hosts. Affinity uses text across the ascendancy. Only one required notable survives composition. Individual lift estimates are multiplied for prioritisation. |
| [trainer.py](../../src/poe2_engine/trainer.py) | Candidate enumeration, blueprint injection, MAP-Elites, tournament, partner comparisons and archive | Queue priority counts ascendancy/skill attempts. Partner selection uses parent and randomness even though a seed can name a partner and lock its supports. Early screens skip the final partner comparison. Distinct concepts compete for the same archive key. |
| tree_optimizer.py, dependency_search.py, gear.py, uniques.py, discovery_goals.py | Path costs, exclusive choices, reservation alternatives, equipment generation and targeted tests | Reuse the actual allocation rules before counting several nodes as jointly available. Some dependency searches require explicit task flags. |
| verifier.py, pob_runtime.py, rotation_optimizer.py, rotation_payments.py, proxy_rotation.py, sim.py, hc_requirements.py | Build legality, per-group PoB witnesses, action timing, resources, encounters and hardcore checks | Carry the selected requirements into verification. Recheck them after every material change. Keep the verified-only rule for interaction credit. |
| pob_optimizer.py, guide_rotation.py, loadout_search.py, lifecycle_curve.py, score_sensitivity.py | Imported-build comparisons, detonator trials, boss/map edits, final re-evaluation and research scenarios | Feed successful changes back as candidate proposals. Keep trial fitness, final guide scores and research rankings distinct. |

### Reproduced observations

- The registry contains 34 claims, with 9 verified, 24 unverified and 1 disproved. The tier-2 hypothesis command returned 49 entries including generated hypotheses. The extracted catalogue reported 20 destructible objects, 86 payoffs and 391 state edges. These counts refer to different populations.
- Normal training calls load_or_discover_mechanism_seeds with auto_discover disabled. All six snapshot cache directories lacked discovered_mechanisms_v2.json. The campaign pinned discovered_combos.json with nine legacy entries. Other proposal paths can still run. The V2 loader returns before reading harvested seeds if its cache is missing. Its schema and tree checks cannot establish a match to all inputs. The configured 75% is a queue ceiling under the default settings, not an observed share.
- A synthetic consumer with a missing provider passed are_bricks_composable. It also passed with a provider and failed with an explicit blocker. This is useful for partial construction. It does not prove the final verifier grants any invalid credit. Add a separate completion check.
- The reset Softcore archive tried 197 skills in 942 episodes. 121 skills had one attempt, including Shield Wall on Amazon. The earlier 2,352-episode archive had 18 of 195 skills tried once and 217 Shield Wall attempts. The different budgets and histories prevent a causal comparison. Tournament expansion prioritises the top 48 skills across four hosts before wider search. Exposure to one unrepresentative host can delay discovery.
- In a private fixed-input replay, the optimiser reproduced the supplied Smith of Kitava code byte for byte. The change from Stampede to Sunder also changed links, curse and passive allocation. Mana waiting fell from 41.06 to 1.04 seconds per 60 seconds. DPS rose from 77,133 to 410,315. Use this as a regression and diagnose each change separately. It is neither a blind discovery result nor evidence that Sunder always wins.

## Package matrix

Store sparse rows for actual providers and combinations. Columns describe what they enable, consume or prevent, with separate map and boss observations. Do not force every character to fill every column.

| Role | Candidate content | Measure on the complete build |
|---|---|---|
| Primary damage and delivery | Main skill, payload, required trigger or partner, links, weapon, hit conditions | Effective hits, paid cycles, boss time to kill, pack coverage |
| Additional damage | Curse, mark, exposure, armour break, buffs, secondary damage and conditional bonuses | Incremental damage after cast time, caps, replacement, ramp and uptime |
| Hit mitigation | Armour, avoidance, block, resistances, conversion and maximum hit protection | Physical, elemental and chaos maximum hits, burst deaths, scenario failures |
| Recovery and resource sustain | Life, ES, mana, leech, regeneration, recharge, reservation, charges and Rage | Resource starvation, net recovery, downtime, attrition and cold start |
| Control and utility | Movement, freeze, stun, ailments, cleansing, automation and positioning | Safe action time, mobility, control windows and survival where measured |
| Clear and playstyle | Pack skill, propagation, persistent effects, weapon swaps and optional boss actions | Maps per hour, deaths, required actions, setup time and swapping cost |

Each row needs a stable ID, source IDs, role set, required and provided states, exclusions, activation and expiry conditions, target, applicable encounters, weapon set, costs, alternatives, claim IDs and evidence state. Record physical allocations once even if they benefit several roles. Keep direct PoB stats distinct from interaction claims. Derive the matrix from existing sources and store generated indexes in the cache. Keep evidence in the existing registry.

### Resolve compatibility in three steps

1. **Reject proven conflicts.** Check weapon and offhand, slots, uniqueness, socket and support limits, tier, budget, character level, attributes, mutually exclusive nodes, attainable paths, keystones and playstyle. Check both weapon sets. Treat a repairable shortfall as an open requirement. Reject a partial candidate only when no legal completion is possible or a rule is disproved.
2. **Find providers together.** Carry open requirements through a bounded search. Branch on the scarcest requirement first. Track available Spirit, reservation, passive and ascendancy points, supports, curse limits, weapon swaps and the action timeline. Detect cycles with no starter. Evaluate net resource flows over time, including shared mana used for damage mitigation. Two pairs can each fit while the triple exceeds the budget. Keep a small diverse set of partial candidates, including low standalone returns. A timeout means unexplored.
3. **Verify the completed candidate.** Require an actual provider for every mandatory condition in the right set and phase. Verify legal paths, enabled gear, effective links and paid rotation in Preview. Test the full build against a legal version without each optional package and against the best replacement at similar cost. For a mandatory enabler compare the whole interaction with a viable alternative. Measure interactions jointly, including costs. Never sum independently observed percentage gains.

### Ascendancies participate from the start

Enumerate reachable node bundles using the real tree graph, prerequisites, exclusivity, point costs and level. Index their effects alongside gems, gear and passives. A required node can start a concept. For each candidate bundle calculate which outstanding needs it meets, which costs it saves and what it displaces. Compare the cheapest legal substitute on another ascendancy. Include a neutral host and an off-affinity host where legal.

For example, compare a legal bundle satisfying sustain and mitigation with a damage-only bundle that requires a mana support and a defensive item. Give the first build the freed link or slot before comparing both in the same simulator. A node solving two bottlenecks can win. Matching multiple labels earns no points. Retain distinct alternatives on a Pareto frontier over damage, survival, clear, cost and action burden. Use existing playstyle fitness for final selection.

For a future no-required-combo mode, distinguish required repeated actions, optional boss utility, passive triggers and movement. Test ordinary packs without boss buttons and charge boss actions only in the boss rotation. A necessary detonator makes a two-action combo. An optional curse can fit a single-attack build. Preserve the current strict mode and partition archives until the new definition is explicitly enabled and tested.

## Implementation sequence and acceptance tests

| Stage | Owner and changes | Exit condition |
|---|---|---|
| 0. Observe | Campaign tooling and trainer. Add versioned discovery manifest, source counts, skip reasons, per-skill exposure and provenance from proposal to final build. Record engine, Preview, data, evidence, economy, settings, RNG and wall time. | A dry run distinguishes missing, stale, empty, filtered and loaded caches. Every scheduled proposal has a disposition. No scoring change. |
| 1. Repair existing handoff | Mechanism loader, trainer, verifier. Give each concept an ID independent of the archive key. Test exact partner and linked supports together. Record mutations as separate descendants. Handle harvested proposals deliberately on a cache miss. Separate cache-dependent integration tests from hermetic fixtures. | A seeded partner survives or yields a recorded rejection. A rejected partner leaves no inherited supports or earned flags. Tests cover resume, stale evidence, budget, SSF, strict one-button and an absent cache. |
| 2. Add a coverage floor | TournamentController and discovery traces. Schedule contrasting legal concept or host trials before repeated polish. Reserve time for a second attempt after an inconclusive screen. Rotate unfinished coverage across sessions. | Under sufficient budget, each eligible skill gets two materially different trials where possible. Under smaller budgets expose deficits and reasons. A failed legal check or cache miss does not count as a successful comparison. |
| 3. Extend the composer | Mechanism bricks, synergy, tree and dependency search. Add multiple roles, alternative providers, multiple required nodes, partial and complete checks and costs per resource. Start in shadow mode with no influence on rankings. | Fixtures cover exclusive nodes, two roles on one node, missing providers, an unstartable cycle, three-way Spirit overspend, weapon swap loss and a weak pair that wins as a triple. |
| 4. Share evaluation | Trainer, optimiser, rotation and verification modules. Screen partner and sustain combinations before expensive tree polish. Replay map, rare and boss rotations. Re-evaluate swaps with full benchmarks and exports. | Same fixed input produces matching links, paid DPS, resource waits and legality across entry points under identical settings. Unknown rates give zero additional official credit. Disproved interactions are blocked. Exported leaders survive reimport. |
| 5. Benchmark and roll out | Research harness and archive tooling. Trial behind a flag with isolated archives, then shadow one real campaign. Keep the prior scheduler available. | Pass the budget-matched gates below. Publish no generated data automatically. Roll back the flag on a coverage, legality, reliability or quality regression. |

Stages 0 and 1 can run beside fixture design for stages 3 and 4. Measure the effect of stage 2 alone before changing the composer. Use the existing [discovery protocol](discovery-method.md), [benchmark](discovery-benchmark.md) and [evidence workflow](mechanics-audit.md). Keep player codes and raw game files private. Use independent holdouts for blind discovery.

### Protect evolution and measure the trade-off

- Compare the unchanged trainer, an evolution control with blueprint injection disabled, coverage-only, package-guided and hybrid variants. The current tournament already contains priors. Define the evolution control precisely and preserve legality and evidence checks in every arm.
- Target 30% independent evolution, 10% coverage, 30% package proposals and 30% refinement after the pilot. Refinement requires a verified positive fitness and some map throughput or boss success. Rank eligible parents by fitness with a repeat penalty. Let available paths use spare time. Track actual worker time. Catalogue gaps guide research and do not require a recommendation for each skill.
- Freeze snapshots, worker limits, seeds and encounter sets. Pair runs by seed and measure rolling one-hour checkpoints and overnight totals. Include cache generation in cold-start comparisons. Also report warm-cache throughput. Run multiple seeds and compare paired differences with uncertainty. Prior winners may seed a separate rediscovery test, never a blind benchmark.
- Use Shield Wall, Comet, a minion family, a trigger build, a resource-constrained build and a defence-led build as diagnostic cases. Include a known off-meta control outside affinity cutoffs. Evaluate unseen families under the existing blind protocol. Keep one blind family active at a time.
- Track time to first viable build, distinct legal concepts per skill, single-attempt rate, misses of known controls, unique discoveries from each path, survival, resource waits, top and median verified quality per family, throughput, peak RAM and export parity. Count failures in denominators. Avoid measuring only global winners.
- Require zero newly credited unsupported effects, zero newly illegal published builds and zero unexplained replay differences. Pre-register acceptable quality and throughput margins from baseline variance. Promote only if coverage improves without a material loss in held-out quality or rare discovery. If one path wins only in certain budgets, use it selectively.

## Initial audit checks before implementation

Ran the tier-2 hypothesis report against the local game index, inspected the registry, cache manifests, training archives and selection paths, and ran a synthetic compatibility probe. Focused tests covered the tournament, starter coverage, composition, feedback, primitive extraction, granted synergies and discovery traces. 33 passed and one skipped because the precomputed mechanism cache was absent. The skipped test includes the seed loader and trainer smoke run, which remain unverified. No full campaign, external gameplay verification or scoring change was part of this audit.
