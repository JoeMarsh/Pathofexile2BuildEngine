# Mechanics audit across build families

## What the evidence covers

The Game Data Index (`game.sqlite`) contains extracted game data. The Mechanics Registry
(`verified_interactions.json`) records specific claims. It is intentionally sparse.
Neither the number of registered claims nor the number of matching names measures
how much of a build works in play. PoB2 is the reference calculator for supported
outputs given explicit inputs. Verify configuration, active weapon set, trigger,
payment and uptime independently. For example, an area radius does not give a hit
count. A legal XML round trip does not demonstrate a rotation.

Use **Official baseline** for the standard engine result. It includes encounter
estimates and has no whole-build verification guarantee. A build's internal
`verified` flag records passage through the build verifier. Only a registry
claim can have the evidence tier **verified**. Keep **Experimental** comparisons
separate from official ranking and do not infer a benefit from an unmatched name.

### Search and replay

1. Freeze a cohort with `scripts/reprice_cohort.py collect`. Include the current
   archive cache, historical checkpoints and matching catalogue index. Run
   `scripts/reprice_archives.py --paired` on its entries with pinned Preview and
   equal seeds and budgets. Reject missing XML, unresolved exceptions and
   changed inputs. Use `scripts/reprice_cohort.py merge` to rebuild both archives.
2. Select `scripts/prepare_refresh.py --repriced <rebuilt> --search experimental`
   for exploratory evolution with a second archive retaining baseline winners
   from the same attempts. Use `--search split` for two independent populations
   of ten workers each, or `--search official` for baseline only. Run the
   prepared supervisor with `--check` and `--smoke` before an authorised start.
   The exploratory population can miss a family that baseline selection would
   retain. Compare independent searches at equal worker time before changing
   long-term allocation. Hourly checkpoints preserve the populations separately.
3. Use `scripts/training_review.py` on checkpoint discovery logs. Review
   `configured_inputs`, `unmatched_sources`, inferred inventories, failed probes
   and discarded alternatives alongside registry hits. Replay an example with
   the logged seed. Trace the configured input through Preview and the simulator.
   Group aliases, eliminate ordinary direct calculations, and register distinct
   unresolved claims with controls and a next test. Report joint scenario
   changes as joint effects. Isolate one assumption at a time before attributing
   a score difference. Regenerate coverage with the review and sensitivity data.
4. The research simulator checks each scenario against the current hypothesis
   tier. Missing or changed tiers require a fresh replay. When no scenario applies,
   keep the estimate empty. Pass a separate `--experimental-cache-dir` to the
   site export and compare corresponding original variants. Never substitute
   the research score into official fields, public rankings or adjusted variants.

## Required coverage workflow for every change

The [interaction registry](../../src/poe2_engine/verified_interactions.json) owns each claim, its evidence, questions and implementation coverage. A rule has one ID. The [parameter map](../../src/poe2_engine/combat_mechanics.json) supplies stat keys, the discovery logs supply observations, and sensitivity runs supply ranking experiments. None is a second checklist. Keep the existing IDs when updating a rule. Search aliases, producer and consumer endpoints before adding a distinct hypothesis. A missing exact skill name is a triage lead.

Before any engine, PoB, trainer, exporter, optimizer, website, inspector, Combat Lab or preview change, record the starting engine SHA and affected rule IDs. Check the current report, read the evidence and identify downstream users. On completion update the records in the same change, rerun affected tests, regenerate the views and attach the change check. A nonmechanical change or unchanged coverage needs an explicit reason. A handoff to an integrator stays open until reconciled. Update these instructions whenever the contract, commands or evidence workflow change.

### Coverage on each interaction

- `coverage.priority` is 1 (first), 2 or 3. Use `next` for a specific test and controls. Open verified rules require it. Hypotheses already have `verification_questions`. Optional `depends_on` lists prerequisite rule IDs. Optional `blocker` pauses the whole task until the evidence or dependency is available. Keep temporary attempts and owner names in the private batch folder.
- `coverage.systems` is sparse. Missing means **unassessed**. Record `state` and a scope-specific `note`. Use `missing` only after checking, `partial` for estimates or incomplete behaviour, `implemented` for an implementation awaiting regression proof, `tested` for the current patch with a passing named regression and controls, `blocked` with the missing prerequisite, or `not_applicable` with the reason. Downgrade stale cells and reopen dependent rules when versions or assumptions change. Never infer completion from a socket, file name, exported value, green unrelated test, or a different system's result.
- `tested` requires `patch` equal to the registry patch and `test` such as `tests/test_spatial_contacts.py::test_shared_patterns_and_contact_bounds`. For external systems use `external:<named scenario and revision>` with a reproducible trace in the private handoff. The validator checks local test names, not pass results or private code. Run the tests. Keep private paths, source, builds and data out of public notes.
- Check all nine systems. **engine** covers shared rules, state, costs, trigger limits and geometry. **pob2** covers Preview witnesses plus positive and negative XML controls. **trainer** covers paid boss and pack outcomes, uptime and score eligibility. **optimizer** covers candidate discovery, constraints, reprice and import round trip, including parallel parity. **website** covers exports, filters, selected variant and visible values. **combat_lab** covers manual and AI actions, targets, movement, procs, buffs and cooldowns. **inspector** covers visible inputs, sources, timing, rejection reasons and event order. **visuals** covers timing, range, impact and effects. **card_preview** covers the matching compact, uncluttered replay. Reuse shared rules and witnesses. Track presentation separately from gameplay.
- Only the evidence tier determines eligibility for scoring. Coverage is descriptive. A tested negative control cannot enable a disproved or hypothetical claim. A verified rule with open cells still needs implementation review. Disproved rules stay excluded with regression guards. Do not equate complete registry rows with complete game coverage.

### Agent commands

Run from the intended engine checkout in its virtual environment. Save the base before editing. The coordinator supplies a shared absolute private batch path to all worktrees. Never use an active campaign as the output directory.

~~~powershell
$base = git rev-parse HEAD
$tool = "scripts/mechanics_coverage.py"
python $tool check
python $tool report
python $tool claim --run $batch --agent $agent --kind research
python $tool check --base $base --rule $id
python $tool finish --run $batch --agent $agent --rule $id --outcome handoff --note $handoff
~~~

For a verified implementation use `--kind implementation`. Use `--system combat_lab` or `--rule <ID>` to narrow a claim. Use a unique agent name. Claim files are exclusive across worktrees. Read `work` from the returned JSON, then load the full record. Set `$id` to the ticket ID. Include test commands, outcomes, revision, remaining gaps and the next discriminating test in `$handoff`. If blocked use `--outcome blocked`, record failed routes and continue. Both outcomes reserve the ID for that batch. Never steal an existing ticket. The coordinator reviews abandoned assignments and starts a fresh batch after reconciling handoffs. A null ticket means no compatible unclaimed task. Switch disciplines, check unregistered leads, revisit blockers with new evidence or report exhaustion. Do not create duplicates to keep busy.

Repeat `--rule` on the change check for every affected ID. Use `--unchanged "specific reason and checks"` for reviewed cells needing no edit or for nonmechanical work. Keep the output with the handoff. The checker compares the working registry with the engine base. Humans and agents identify the affected IDs, including those from sibling projects.

The generated [coverage tool](../../scripts/mechanics_coverage.py) writes a filterable HTML table, CSV and machine-readable JSON under `build/mechanics-coverage`. Never edit or commit these views. Pass the same optional `--review <review.json>` and `--sensitivity <comet-sensitivity.json>` to report and claim. Regenerate stale reviews from the original frozen logs. Compare only identical cohorts within one mode and lane. Replays without all counterfactuals stay unranked. Explicitly disabled training assumptions already contribute zero. Prioritise observed winner, top-ten and pair changes, then priority, distinct exposed arms and attempts. A blank is unknown. Historical experiments guide research only. Confirm current impact with fresh matched controls.

### Parallel overnight handoff

Freeze training and its inputs before starting research. One integrator owns the merged registry. Research agents use separate working copies or submit proposed edits keyed by ID. Start a gameplay, a calculation and a cross-system audit in parallel. Claim distinct IDs from the same batch, including independent high-impact work when another investigation is blocked. Inspect completed hourly checkpoints, separate replay from hybrid logs, and retain every failed attempt. Rebuild the private review with each stable window and reconcile outstanding tickets before rotating batches. Keep unverified assumptions, experimental patches and estimates out of the running trainer and publication pipeline. After each accepted change recheck affected winners on isolated copies, including one unaffected control. No automatic publication.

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
