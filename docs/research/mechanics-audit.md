# Mechanics audit across build families

Use the [single-family operator guide](discovery-method.md) for experiments and [blind benchmark](discovery-benchmark.md) for transfer tests. Keep one family in active blind evaluation at a time. Independent agents can investigate distinct claims in parallel. A fixed-build audit and a new blind discovery run answer different questions.

## Shortest path to a dependable release

1. Keep the current site and prior archives available. Reconcile competing engine and Preview changes in a candidate checkout. Confirm the actual worker paths and freeze the package, game data, rules, market and training settings. Run a small isolated end-to-end smoke test covering standard, one-button and hardcore, one known legal control and one invalid control. Verify worker completion, save, export and reimport.
2. Train into fresh isolated archive, experience and output paths. Check resolved paths including junctions. A reset removes an existing target archive. Use the standard and one-button partitions and their intended budgets and playstyles. Avoid duplicate aliases, simultaneous writers and CPU oversubscription. Do not alter a running campaign or enable automatic publication.
3. In parallel, inspect the current export, investigate high-impact rules, improve checks in separate worktrees and prepare website validation on frozen fixtures. Reserve worker capacity for training. A fix that changes search decisions belongs to a new candidate. Quarantine affected results if needed. Display-only changes can be tested independently.
4. Review the new export privately. Check every variant's IDs, eligibility, numbers, share codes and links, then reimport the leaders of every public view, changed builds and all flagged cases before widening coverage. Compare old and new ranks, disappearing recommendations and user-visible numbers. Check desktop and mobile browsing, selection, sharing and imports. A passing structural audit does not establish gameplay accuracy. Withhold affected recommendations until resolved. Retain a known-good release and publish only when authorised.
5. Use verified credit alone for official selection. Keep research estimates separate. A comparison control can rerank a fixed eligible cohort only after its alternatives are comparable. Preserve original ranks and qualification, explain assumptions, label missing data and never fill gaps with another score. Keep historical Engine Score labels until coverage is demonstrated. A ranking change from regenerated data must be explained independently of a UI sort.

## Start with a build, finish with a shared rule

Use the existing [interaction registry](../../src/poe2_engine/verified_interactions.json) for claims, evidence and verification questions. Use the [hypothesis tool](../../scripts/combo_hypotheses.py) to obtain candidates. The same rule can affect many families. Keep the reverse mapping from rule IDs to affected builds in generated local analysis. Keep ownership, attempts, files and blockers in the run folder. They are temporary work records and have no scoring semantics.

From the engine root with the intended engine environment active, check these entry points.

~~~powershell
poe2-engine audit --help
poe2-engine audit-exports --help
poe2-engine audit-pob --help
python scripts/combo_hypotheses.py --tier 2 --json --top 1000
python scripts/combo_hypotheses.py --tier 2 --scope comet --json
~~~

The scope option is available in the Combat Lab worktree. Inspect the registry directly for omissions, existing verified rules and disproved claims. The report includes discovered candidates and can truncate results. An empty report alone never establishes coverage.

## Stages and exit checks

1. **Freeze the baseline.** Pin game patch, client build and index fingerprint, engine, Preview, registry, market, budget, level, playstyle, input files and seed windows. Keep the original score, XML, export, reimport, failures and warnings. Use isolated output paths. Exit with a reproducible manifest and a denominator including failures.
2. **Inventory the catalogue.** Run engine and export audits. Record every build and variant, group identical mechanical profiles and preserve aliases. Group families by the mechanics they exercise. Include different costs, weapons, recovery models, delivery, triggers and defences. Select a typical build, a boundary case and a negative control per interaction. Exit when every variant maps to a profile or a recorded failure and every family has an owner.
3. **Trace one family end to end.** Run the checklist below on representatives and automate it over all variants. Start from the actual imported character. Identify missing evidence and the first layer where actual and expected behaviour diverge. Map findings back to existing rule IDs. Add a hypothesis only for a distinct unresolved interaction. Exit when every source has a disposition, including dormant effects and unmodelled behaviour.
4. **Measure impact and assign work.** Compare fixed builds under verified, estimated and favourable assumptions where supported. Drop each assumption in turn, use matched seeds, test shared prerequisites together and repeat close races on fresh seeds. Measure score deltas, strict pair reversals, winner and top-cutoff changes, and affected distinct profiles. Separate gameplay replay and training results. Mark missing measurements explicitly. The three-score adapter currently covers Comet. Reuse the scoring utilities and add family-specific witnesses before claiming wider coverage.
5. **Research and repair one claim.** Follow the evidence procedure below. Correct the earliest faulty layer, then downstream consumers. Prefer extraction, PoB calculations, bridge, shared engine mechanics and scoring over presentation patches. Check candidate selection, earned configuration, paid rotations, recovery, simulator, archive eligibility, export and Lab. Exit with a reproducer and tests or a precise blocker and next experiment.
6. **Review and integrate.** A separate review checks version applicability, controls, hidden credit and affected consumers. Keep the existing tier policy. Never promote a claim based on ranking impact or automatically from a passing test. One integrator merges registry changes and checks conflicting IDs. Re-run the original case, negative controls and all affected families, then the repository test suites. Preserve both results. Failures remain visible.
7. **Re-evaluate the search.** Rescore the frozen cohort first. After the accepted rule changes, run a separate authorised training campaign on matched inputs and evaluate an unseen family with held-out seeds. Keep reference choices out of generation. Compare legality, resource use, build diversity, rank changes and reproducibility. Preserve historical campaigns. Publication is separate.
8. **Expand and maintain.** Pick the next family that covers the most material untested rules. Include spells, attacks and movement, persistent damage, triggered and spawned objects, companions, then hybrids as coverage warrants. Revisit low-impact and blocked claims each cycle. On a patch, invalidate affected evidence and repeat the affected checks. Track build coverage, rule coverage and search transfer separately. Report remaining unknowns even when a family passes.

## Build checklist

- [ ] Account for levels, attributes, requirements, unique restrictions, items and rolls, weapon swaps, passive pathing, ascendancy, choices, jewels, charms and reservations.
- [ ] Inspect active and granted skills, support compatibility and links, disabled groups, minions, auras, keystones and stat sets. Compare stored, exported and reimported state.
- [ ] For every effect record source, prerequisite, target, action cost, cast time, trigger order, travel, hits, overlap, cooldown or charges, duration, refresh, expiry and failure cases where relevant.
- [ ] Check life, mana, energy shield, damage routing, regeneration, leech, flasks, ailments, boss control, target resistance and survival. Include no-resource, no-target, immune and interrupted controls.
- [ ] Reconcile direct Preview calculations, training assumptions and observed encounters separately. Account for every press, release, cancellation, proc and cooldown where instrumentation exists. Distinguish observed, controlled only, passive, ineligible, unobserved and unsupported. Record missing instrumentation.
- [ ] Identify score credit without evidence, including defaults and heuristics outside the registry. A forced state measures its effect while active. Verify how it is earned separately.
- [ ] Run the same rule against another affected profile and one unaffected control. Reopen the family if a shared change moves its result materially.

## Research and version continuity

Record four separate questions where relevant. What is the value? What triggers it? How often can it happen? How much benefit is actually realised? A verified activation can coexist with uncertain uptime.

1. Check [the local index and matching installed files](local-game-index.md). Match internal IDs, exact stat set, quality, support, level and units. Save relevant values and provenance.
2. Search official descriptions, patch notes, hotfixes and developer replies. Cross-check wiki histories, databases, forum posts, community experiments, issue discussions, guides and videos. Search aliases, internal names and counterexamples. Follow citations back to their source. Repeated copies count once.
3. For older evidence, establish the original tested patch. Check changes from then through **1.0.0** and onward to the target, including lettered patches and changes to parent systems. Compare old and current fields when possible. Record sources searched, versions, dates and differences. Keep historical results pinned.
4. Treat silence as supporting continuity when the original result was demonstrated, comparable fields and prerequisites still match and there is no contradictory evidence. Record exactly which checks support carrying an existing verified rule forward. Retain its provenance. Older sources alone cannot establish a new verified interaction. A missing changelog, unknown version or contradictory evidence warrants an explicit gap. Prioritise rechecking high-impact carryovers.
5. Reproduce with pinned Preview and engine controls. For uncertain server behaviour inspect existing footage first. Record URL, timestamp, patch evidence, visible loadout, sequence and confounders. Seek both a success and a failed condition. An inaccessible clip, title or description is only a lead.
6. Before proposing a character build, try existing recordings, comparable builds, shared setups and the cheapest controlled test that isolates the rule. If blocked, record what was tried, the remaining question and the minimum capture needed. Continue another task. Never infer disproof from an absent proc.

## Scheduling and handoff

First contain illegal or unearned score credit. Next prioritise winner changes, widespread dependencies and cutoff changes. Then handle local score differences and unresolved coverage gaps. Sort by likely effort inside each group. Batch simple file checks, then isolated probes, then multi-system and gameplay questions. Start a difficult high-impact investigation alongside quick checks. Revisit the oldest deferred claim each batch. Avoid treating an unmeasured mechanism as low impact.

Suggested first batch for Comet

| Owner | Assignment | Return |
|---|---|---|
| Evidence agent | `breach_flame_uptime` | Compare default, zero and observed stack counts. Find versioned stack and uptime evidence. |
| Rotation agent | `living_bomb_fire_pickup` | Trace threshold, paid casts, detonation, collection and first eligible consuming cast. |
| Gameplay agent | `comet_close_cast_control` | Compare near and far single casts, first free movement, release and impact. Exclude queued casts and dodges. |
| Integrator | Baselines, conflicts and independent review | Check negative controls, rerun affected profiles and update the shared registry and priorities. |

Assign one claim and one writable area per agent. Parallel researchers can return proposed registry edits keyed by ID. Use separate worktrees for overlapping code changes. A later agent can independently review the same claim. Keep private inputs and generated reports outside the public repository.

### Copyable agent assignment

~~~text
Investigate <rule ID> for <family and frozen manifest>. Own <paths> only.
Read the registry, version history, prior attempts and affected builds.
State the precise claim, alternative explanation and smallest discriminating test.
Follow the evidence and version checks. Run positive and negative controls.
If a supported fix is in scope, add a failing regression, fix the shared cause,
then rerun the controls, affected cohort and relevant suites.
Return findings, source versions and links, measurements, changed files,
before/after scores, remaining uncertainty and proposed registry update.
Keep unverified credit off. Do not promote rules, retrain, publish or edit
other agents' files as part of a research assignment.
If blocked, save the exact missing evidence and next test, then take the
next unclaimed assignment in your area. Do not repeat exhausted searches.
~~~

A batch is complete when every assignment has a reproducible result or an actionable blocker, all admitted changes have review and passing checks, and affected recommendations have been remeasured. A blocked claim remains open. The next batch starts from the updated evidence and measured impact.

## Rolling overnight checks

Use one continuous campaign. Pin the engine, Preview, input data and configuration in an isolated checkout before launch. Keep other PRs in a separate checkout. Never update the trainer's dependencies in place.

Run `python scripts/snapshot_archive.py <archive.json> <new-hour-directory> --revision "<engine / Preview / data / config IDs>"` for each active archive. Use the pinned IDs from launch. This command checks stable bytes and basic entry structure. It does not certify legality or run a scheduler.

Every hour, have one reader copy completed archives into a new directory outside the campaign. Check that the source bytes still match after copying, parse the copy and validate its build ID, variant and completion metadata. Retry changed or partial files later. Record the revision set, time and content hashes. Reuse earlier checks for identical inputs. Record missing builds separately from failures. A snapshot can span different generations.

- Hours 1 and 2. Check the first completed builds for legality, resource budgets and missing data. Compare the previous release and inspect large changes.
- Hours 3 and 4. Reimport changed leaders from each view and investigate score or eligibility disagreements. Expand to other changed variants when capacity permits.
- Hours 5 and 6. Replay the most sensitive interactions and investigate shared unknowns in the mechanics registry. Include low-coverage classes and one-button variants.
- Hours 7 and 8. Test the candidate export, browser optimizer, share codes, mobile layouts and leaderboard on the copies. Compare any incoming Preview patches on the same fixtures.
- Final hour or early stop. Reconcile all remaining changes against the final completed snapshot. Report coverage, regressions, blocked recommendations and which results a dependency change invalidates.

Run the checks on completed data as soon as available. If a batch is empty, continue the existing registry queue. Use separate caches and throttle checks if training slows. No automatic rule promotions or publication.
