# Mechanics audit across build families

## Resume here

This document holds the process. What is running, what comes next and what is blocked stands in the private work log of the main checkout, which Git ignores: `build/STATE.md` first, then the newest entries of the ledger and the audit list it links to. Refresh `build/STATE.md` at every handover and whenever a run or an audit starts or ends, and give each entry the time from the system clock.

To pick up the work in a fresh session:

1. Read `build/STATE.md` in the main checkout. It names the worktree with the current engine, the session that writes there, the batch folder and the virtual environment. Use this document from that worktree, because the copy in the main checkout can be older. Check that the processes it names still run before you start anything beside them. Leave a running campaign alone.
2. Run `python scripts/mechanics_coverage.py check` and `python scripts/registry_migration.py --strict`. Both must be clean.
3. Take the first open task that nobody holds. Claim a rule with `python scripts/mechanics_coverage.py claim --run $batch --agent $agent --rule $id`, where `$batch` is the batch folder from `build/STATE.md`. `"ticket": null` means that someone else holds the rule or that it does not fit, so take another one. Read its registry entry and its records in `build/audit-evidence`, then follow [Evidence levels decide the status](#evidence-levels-decide-the-status).
4. Log the result in three places: the claim's `validation`, `parts` and `coverage` in the registry, the evidence records in `build/audit-evidence`, and one dated line in the ledger. A record that exists only in a temporary folder does not count, because nobody can check it later. An auditor hands over the proposed registry entry and its evidence records. Only the integrating session writes the registry, the ledger and the engine.
5. Close the claim with `finish`, run the change check with the affected rule IDs, then the tests, then commit locally. The check wants a changed `coverage` or `validation` for each affected rule, or `--unchanged` with a reason. The commands stand under [Agent commands](#agent-commands).

| Needs the owner's OK each time | Goes ahead without asking |
|---|---|
| Publishing or changing the website | Research, evidence and rule status by the table below |
| Pushing to GitHub, opening, merging or closing a pull request | Fixes in the engine worktree with tests, local commits |
| Downloading files, stopping programs that others started | Rescoring, training runs and private exports |

Words used here and in the private files: a **list** is one ranking of saved builds, one per budget and mode such as endgame, hardcore or league start. A **popular build** is an Ascendancy with a main skill among the 50 most played. **work-xx** is the folder of one audit package. A training run **trains** when its log shows new tries and its first hourly checkpoint exists.

### Goals for a game patch

The number of verified rules is no finish line. These three goals say when a patch is done:

1. The 50 most played builds each have a sensible score, and training finds most of them by itself. Lists of played builds are the yardstick and may fill gaps, but a build that was seeded from one does not count as found.
2. The top 20 builds of every list move by less than 2 points from one rules version to the next.
3. Missing popular builds come before more audits. Where both compete for time or memory, the builds go first.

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
   prepared supervisor with `--check` and `--smoke` before the start.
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

### Evidence levels decide the status

A fixed rule sets the status of a claim, so nobody has to approve claims one by one. Record it in the rule's `validation` block. The loader refuses a rule whose level and status disagree.

| Level | Evidence | Status |
|---|---|---|
| `strong` | Client data or official text, plus an independent confirmation for the current patch (footage or a second reliable source), and nothing solid against it | `verified`, paid as shown |
| `good` | Client data or official text settles what it does, and footage gives how often | `verified`, paid at the cautious low rate named in `validation.rate`, never the average |
| `weak` | Anything less, popularity alone included | `unverified_hypothesis`, earns nothing |
| `against` | Solid evidence contradicts it | `disproved` |

1. Collect the evidence and limit the wording to what it shows. Keep an open point as an `unresolved` part. It earns nothing, even when the rest of the rule is verified.
2. A second auditor who did not collect the evidence tries to refute the claim from the sources themselves. Record who checked and what they tried in `checked_by` and `refutation`. A claim that nobody tried to refute stays `weak`. For k of n uses take the lower end of a 90% interval over footage of the current patch.
3. Reprice the affected leaders before and after and put the result in `score_effect`. When a leader moves a lot, look for an exploit before accepting the change. The effect on scores never raises a level.
4. Fill in `checked`, `patch`, `sources` and `overturned_by`, the finding that would change the level. The coverage report lists level and date, so any rule can be looked up again.
5. Check a rule again when a patch touches it, and when a build that relies on a `good` rule enters a top 20. A new patch takes the credit away until then. Downgrade by the same table, without asking. The recheck for 1.0.1 (24 December 2026) compared the cited game rows and keyword texts by their Id, because row numbers shift between patches. Only the trap limit and the Aftershocks of Molten Fissures changed, and both are read from the loaded data. All 26 verified rules keep their credit.

**Write down how to count before counting.** Two careful auditors read the same film and found that 21% or 51% of totem slams reached the boss, depending on which slams they counted as misses. Choosing between such numbers afterwards is choosing the result. State what counts as a try, what counts as a success and which tries are left out before the film is opened. Give the next auditor the same text. If two readings were already possible, the rule stays closed until another player's film is counted under one fixed text.

### Effort follows the damage a wrong rule could do

| A leading or popular build could move by | Check |
|---|---|
| Under 2 points | None. Log the claim and park it |
| 2 to 5 points | One auditor and a short attempt by another to refute it |
| Over 5 points | Full check with footage and a second auditor who goes through the sources |

Give a claim about an hour. Then decide on the evidence there is: a cautious value, or parked with the one missing item named. Training never waits for an audit. New verdicts go in as one batch with the next rules version. A verified rule that earns points without a logged level is checked before new claims, because a mistake there already shows in the lists.

### Guard every batch before it counts

A wrong rule may cost a build some points. It may not carry a build to the top or break one that a player follows. Before a batch of verdicts counts in training or an export, test the top 20 of every list and the popular builds with and without the new rules:

~~~powershell
$guard = "scripts/rule_guard.py"
$run = "$batch/guard-1"   # a new folder
python $guard pick --cohort "$cohort/entries.jsonl" --also "Deadeye::Rapid Shot" --out "$run/picked.jsonl"
python $guard off --rule $id --out "$run/off.json"
python $guard freeze --dest "$run/on"
python $guard freeze --dest "$run/off" --registry "$run/off.json"
python $guard rescore --engine "$run/on" --picked "$run/picked.jsonl" --out "$run/on-result"
python $guard rescore --engine "$run/off" --picked "$run/picked.jsonl" --out "$run/off-result"
python $guard compare --on "$run/on-result/results.jsonl" --off "$run/off-result/results.jsonl"
~~~

`$cohort` is the folder that `scripts/reprice_cohort.py collect` wrote. Name every popular build with `--also ASCENDANCY::SKILL`. `off` takes `--rule` several times and accepts verified rules only. `freeze` copies the working files as they are, uncommitted edits included, with the game data and prices from `data/cache` or `--cache`. `rescore` uses the same seed and run counts on both sides, needs `POE2_GAME_INDEX_DB`, and stops with exit code 75 when memory gets low. Run the same command again to continue. Never put `off.json` into a working checkout.

A batch with code changes needs a third comparison. Freeze the last scored version with `freeze --commit <commit>`, rescore the same builds in it and pass its result as `--off`. That shows what the whole batch does, corrections included.

Switching a verified rule off must take its score away. When the damage of a build that uses it stays the same, some code pays for the mechanic without asking the registry. Find that path and put it behind the rule before anything else.

- **Moves and leaders.** `compare` flags a build that moves more than 5 points and a build that leads its list only with the rules. Find the cause before the rule counts. The same numbers go into `score_effect`.
- **Does the build still work?** Before an export run `off --level good`, which switches off every less certain rule at once, and `compare --playable`. A build passes when it still kills bosses in half of the fights, survives 80% of its maps and keeps 80% mana uptime, even with a lower score, or was that weak already with the rules. These floors only find builds that fall apart. Qualification thresholds stay as they are. Keep a build that fails out of the default list.
- **Removing a bad rule.** Change its status in the registry, which takes away its credit everywhere, and rescore the builds that used it. The rest of the batch stays.
- **Builds that fall with a correct rule.** Their links were chosen for the old rules. Between the rescoring and the next run `scripts/retune_fallen.py` tunes every build that lost 3 points or more, supports first, and adds the better versions to the archives. Name each older archive with `--before`.
- **Spot checks.** After each batch check a small random sample of `good` rules again from the sources. If more than about 1 in 10 is wrong, tighten the `good` level.

The guard cannot see a rule that is wrong by 2 or 3 points, a wrong `strong` rule or a simulator that is too kind. The spot checks, the recheck after a patch and the comparison with played builds are there for those.

This rule covers mechanics only. Publishing the website, pushing to GitHub and opening pull requests need their own permission. An older verified rule without a `validation` block keeps its status, and the migration report lists it as a note until its evidence is logged.

### Which claims are worth researching

Research an unproven claim only if it could move a leading or popular build by 2 points or more. Set `coverage.priority` to 1 for these, to 2 while the effect is unknown and to 3 for the rest. Mechanics that players use a lot count as 1 or 2 even when none of our builds uses them. A claim of priority 3 stays unproven, earns nothing and is parked with `coverage.parked`: `effect` (the estimate), `measured_on` (which builds) and `returns_when` (a patch change, a build that uses it entering a top 20 or becoming popular, or several small claims that add up to 2 points on one build).

Sort the open rules again after each rescoring, in this order. First compare our builds with the most played ones of the league and note for each gap which unproven rule causes it. Weigh a rule by the players behind its gaps. Then count how many of the 20 best builds of each list name its skill, support, unique or notable. A rule with neither is priority 3, unless it concerns every boss or map. Rules that many leading builds touch need a measured effect before anyone looks for film.

### Parts, credit decisions and strict loading

- A rule can split its claim into `parts`. Each part has a `kind` (`fixed_value`, `eligibility`, `frequency` or `benefit`) and a `state` (`supported`, `unresolved` or `excluded`). A supported part needs `evidence` and a `scope`. An unresolved part needs a `next` test. Evidence of kind `client_text` quotes the game's own description with build, patch, table row and text. Use it where no stat ID carries the rule. Only a supported part of a verified rule earns official credit. A verified rule with an unresolved favourable part keeps its supported parts and prices the rest at zero.
- The registry loader is strict. A malformed rule, an unknown key, a missing prerequisite or an unknown evidence format stops the load. A verified rule whose own evidence is incomplete loads with a credit blocker, prices as Tier 2 and earns nothing until it is repaired. Run `python scripts/registry_migration.py --strict` after any registry edit. Pass `--db` to check cited client stats against the extracted index.
- Engine code that applies a favourable mechanic asks `official_credit.allowed(rule_id, part)`. The answer is recorded as a credit decision with the rule, part, amount, unit and reason. Add new favourable effects behind this gate with a registry rule in the same change. Do not add a name-based multiplier, buff flag or uptime estimate outside it. `official_credit.trace()` collects the decisions for a run and `credit_decisions.reconcile` checks that paid credit equals the allowed decisions.
- An unresolved rule can be applied only inside `research_search.experiment({...})`. Scores produced there are experimental, are stored separately and never qualify, certify, rank or export.
- `python scripts/evidence_queue.py build` lists the open questions once each, with dependencies and the cheapest source that could answer them. `check` and `summary` validate evidence records and report yield by source. They propose dispositions. After the independent check the integrator applies supported findings to the registry by hand. `python scripts/assumption_sensitivity.py` measures how far each unresolved assumption moves a fixed candidate. A large delta ranks the question. It is not evidence.

### Pinned runs, qualification and qualified files

A pinned run is a private folder made by `run_context.RunContext`. It holds a manifest of the engine, bridge script, registry, Preview revision, client index, catalogues and market snapshot, plus every archive, cache, feedback file, candidate stream and export the run writes. `train_on_simulator(run=...)`, `export_static_site(run=...)` and the `--run-dir` option of `train` and `export-site` use it. A run refuses a live or campaign location, a path outside its folder, a second user of the same folder, changed inputs on resume and an archive written under another manifest. A worker checks its loaded engine, bridge, registry and calculator against the manifest before each task. A resume after an input change is only possible as a labelled historical replay. A run started without the installed client is labelled analysis. Neither can produce a qualified file. A run without a folder still works and nothing it writes can be called qualified.

A frozen engine or Preview copy names its commit in `pinned-revision.json`, because a copy has no Git data of its own and may sit inside another checkout. Game constants are read from the catalogue folder that was loaded, never from the default folder.

A verified archive entry stores the exact loadout that was priced in `priced_spec`, with a digest of the entry fields that describe the build. `trainer.saved_priced_spec` returns it only when the entry is verified, undamaged and unedited. Replay (`archive_reprice.restore_priced_build`) and the published guide (`site_exporter._priced_site_build`) both start from it for the same budget and control scheme, so the guide is the build that was tested. Another budget, another control scheme and entries saved before this field are still rebuilt and re-tuned, and the result is a different build from the one that was priced. When you add an archive field that changes the loadout, add it to `trainer.LOADOUT_FIELDS`.

A file's identity (`artifact_check.artifact_id`) is the digest of its canonical XML. Attribute order and formatting that XML treats as equal do not change it. Any value, text or element order does.

Search trials and qualification are separate records on each archive entry. `trial_account` describes the screen and promotion that scored it. `qualification` is the stored result of `finalist_qualification.assess`, which sends the exact priced boss and map evaluations and their encounter inputs through `certify_build` on held-out seeds. The trainer calls it for a promoted finalist after fitness is fixed. `reprice_entry(qualify=True)` calls it for a replay. Selection, archive admission and bandit rewards never read it. Current softcore qualification is `sc_finalist` with 280 maps and 140 bosses, read from `certification.PROGRESSIVE_BUDGETS`.

`qualification.role_qualification` and `finalist_qualification.problems` decide whether a stored record still confers anything. A bare `certified` flag, a legacy row, a contender stage, an incomplete workload, another role, another manifest or a build whose reopened numbers differ confer nothing.

The exporter decides claims last, from final bytes, in `finalist_qualification.export_claims`. A file is called qualified only when its stamp matches its bytes, Preview reopens it without a problem, its numbers, sockets, gear and weapon sets equal the assessed build, every rare has a legal affix witness and its price is the assessed one within budget. The variant the exporter derives for the guide is checked first. When that is another build, the assessed build's own file is checked the same way and offered as `qualifiedArtifact` beside the guide, which stays research with its reasons. `qualified.json` lists every qualified file and every research variant with reasons. `qualifiedRoles` on a card means the guide itself qualified. `qualifiedFiles` means some exact file did. Run `finalist_qualification.check_site(data_dir, worker)` on any written export before relying on it. It recomputes identities from the stored codes and reports any card, list, alias or file that claims more than the evidence.

With a stream path or a pinned run the trainer appends one row per proposal to `candidate_stream`, including rejects, failures and cancelled work, with operator, parent, seeds, cost, the selection scalar and the four measured objectives. A missing measurement stays missing. `qualified` in a row means admissible to selection after screening. Independent qualification is reported separately in the same row. Recording changes no selection.

Run `python scripts/phase_a1_acceptance.py --help` for the fixed end-to-end control. It needs a fresh output folder and pre-registered controls.

### Agent commands

Run from the intended engine checkout in its virtual environment. Save the base before editing. The coordinator supplies a shared absolute private batch path to all worktrees. Never use an active campaign as the output directory.

The coordinator starts a batch by freezing the question queue, ordered by priority and then by how many good saved builds use a gem, item or passive that the rule names. Use archives from a completed checkpoint. A count of 0 can mean that a rule names a state that applies to every build, so read those by hand.

~~~powershell
$queue = "$batch/queue.json"
python scripts/evidence_queue.py build --archives $archives --out $queue
python scripts/evidence_queue.py brief --queue $queue --rule $id --run $batch
python scripts/evidence_queue.py status --queue $queue --run $batch
~~~

`brief` prints the complete assignment for one rule: the claim, its open questions with their IDs, the evidence so far, the order of sources and the fields each record needs. Give an agent that text. Agents write what they checked to `<rule>.evidence.jsonl` in the batch folder, including searches that found nothing. `status` lists every ticket with its age, its records, what is wrong with them and which questions nobody answered.

~~~powershell
$base = git rev-parse HEAD
$tool = "scripts/mechanics_coverage.py"
python $tool check
python $tool report
python $tool claim --run $batch --agent $agent --kind research
python $tool check --base $base --rule $id
python $tool finish --run $batch --agent $agent --rule $id --outcome handoff --note $handoff
~~~

For a verified implementation use `--kind implementation`. Use `--system combat_lab` or `--rule <ID>` to narrow a claim. Use a unique agent name. Claim files are exclusive across worktrees. Read `work` from the returned JSON, then load the full record. Set `$id` to the ticket ID. Include test commands, outcomes, revision, remaining gaps and the next discriminating test in `$handoff`. If blocked use `--outcome blocked`, record failed routes and continue. For a hypothesis both outcomes are refused until complete evidence records exist, because a note alone cannot be checked or added up. Both outcomes reserve the ID for that batch. Never steal an existing ticket. The coordinator reviews abandoned assignments and starts a fresh batch after reconciling handoffs. A null ticket means no compatible unclaimed task. Switch disciplines, check unregistered leads, revisit blockers with new evidence or report exhaustion. Do not create duplicates to keep busy.

Repeat `--rule` on the change check for every affected ID. Use `--unchanged "specific reason and checks"` for reviewed cells needing no edit or for nonmechanical work. Keep the output with the handoff. The checker compares the working registry with the engine base. Humans and agents identify the affected IDs, including those from sibling projects.

The generated [coverage tool](../../scripts/mechanics_coverage.py) writes a filterable HTML table, CSV and machine-readable JSON under `build/mechanics-coverage`. Never edit or commit these views. Pass the same optional `--review <review.json>` and `--sensitivity <comet-sensitivity.json>` to report and claim. Regenerate stale reviews from the original frozen logs. Compare only identical cohorts within one mode and lane. Replays without all counterfactuals stay unranked. Explicitly disabled training assumptions already contribute zero. Prioritise observed winner, top-ten and pair changes, then priority, distinct exposed arms and attempts. A blank is unknown. Historical experiments guide research only. Confirm current impact with fresh matched controls.

### Parallel overnight handoff

Start research beside training only when the campaign is a frozen copy (`prepare_refresh.py`). One integrator owns the merged registry. Research agents use separate working copies or submit proposed edits keyed by ID. Start a gameplay, a calculation and a cross-system audit in parallel. Claim distinct IDs from the same batch, including independent high-impact work when another investigation is blocked. Inspect completed hourly checkpoints, separate replay from hybrid logs, and retain every failed attempt. Rebuild the private review with each stable window and reconcile outstanding tickets before rotating batches. Keep unverified assumptions, experimental patches and estimates out of the running trainer and publication pipeline. After each accepted change recheck affected winners on isolated copies, including one unaffected control. No automatic publication.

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

### Audit the leaders first

Training pushes the archive towards whatever the engine overpays. The leading builds are therefore the shortest list of likely errors, and this audit finds more than working through the registry in order.

1. Count the main skills, supports and forced conditions of the saved builds in a completed checkpoint. Take the most common ones and every skill whose price stands out.
2. For each, list what the price assumes: the stat set, uses per second, hits per use, charges, stacks, conditions and the share of the fight they last. Compare each with client text and stats.
3. Reprice the saved build without the doubtful part and record the ratio of new to old damage. A ratio near 1 needs no further work.
4. Fix a part that lacks its prerequisite in the bridge or the shared rotation code, and add a registry rule and a test with a positive control. Leave an undecided claim as a hypothesis with both ratios.
5. Reprice the archive under a new `SIM_VERSION` before training again. Old and new scores cannot be compared.

On 22 December two agents did this, one for minion builds and one for spells and attacks. It led to 13 corrected prices and 4 open questions. Most affected builds lost between a tenth and four fifths of their damage, and two skills lost all of it. The rules are in the registry and the tests in `tests/test_audited_prices.py`.

Repeat the audit after a few hours of training, because the search moves to the next error at once. The second round found that Incinerate, by then first in four of six searches, was paid 1.2 to 2.6 times too much. Version matched footage settled it: a boss life bar read frame by frame shows how damage builds up, which no sheet does.

Five patterns caused most of the later errors. Check them first for a new skill:

- **Time counted twice.** Two skills need the same hands, and both are added at their full rate. Look for `includeInFullDPS` on a second group and check that the paid cycle shares the time between them.
- **Half of an absence.** A minion, object or resource is charged for coming back but not for the time it was in use.
- **A number that already contains the crowd.** Preview's damage of a Minion skill is that of the whole army, and the burn of a volley is that of one Ignite. The map model multiplied the first by six monsters for every attack, and the boss price multiplied the second by the overlap of the fragments. Minion builds lost 3 to 5 points and Incendiary Shot 18. Before a factor for hits, projectiles or reach is applied, list what the damage figure already includes.
- **A steady value on a fresh target.** Preview's Ignite is the strongest of many that overlap after seconds of steady use. The first use on a map pack gives a weaker one, and a burn needs its time to kill. Flame Wall cleared packs in half a second that way. Ask how long the monster has been burning before you pay a steady number.
- **An estimate that picks.** The skill for clearing packs was chosen by a formula and was wrong for 10 of 25 builds. `_fastest_clear` in `trainer.py` now lets a short map simulation choose among the best four. Errors in that simulation therefore steer the search, so audit its assumptions for every skill that it starts to prefer. That audit found what the new choice had missed. Six picks lacked the Strength for Volcano, five had a lineage support that nobody paid for, and a cast could kill part of a monster and pass the rest on. Whenever something new is picked, check first that the build can use it and pays for it.

The third round found six skills paid for a prerequisite nobody supplied: Elemental Sundering without an Ailment, Detonate Dead and Kelari's Malediction without a Corpse, and triggered parts of Viper Strike, Shred and Shadow Extraction. Two quick scans over all saved main skills find this kind. Read each skill text for words such as consume, when or if, and list every damage part besides the main skill in Preview's `SkillDPS`. Ask what supplies each condition on a lone boss.

### Close gaps as they appear

An audit that logs an open question is not finished, unless the [effort table](#effort-follows-the-damage-a-wrong-rule-could-do) says that the question is too small. Keep one rolling list of gaps in the private batch folder beside `queue.json` and work on it for as long as training runs.

1. The agent that finds a gap which could move a leading or popular build by 2 points or more tries to close it before reporting, with at least two independent kinds of source. A gap stays open only with the exact missing evidence, the sources that failed and the lowest and highest price it allows.
2. When an agent reports, the integrator checks the deciding claims, applies or queues the fix, moves the remaining gaps to the list and starts the next package at once.
3. Order the list by risk. First come gaps where a build earns score today on an unproven point, then the number of good builds the rule touches, then the possible price change. `queue.json` shows every hypothesis as excluded from credit, so check the pricing code for the first group.
4. While such a gap is open, the next rescore pays the supported parts only.
5. A blocked gap returns to the list when a patch, new footage or another kind of source could settle it. Do not repeat a search that failed.
6. An error in Path of Building goes into [pob2-changes.md](pob2-changes.md) in the same change, with its evidence and whether it needs a PR in the official project.

## Stages and exit checks

1. **Freeze the baseline.** Pin game patch, client build and index fingerprint, engine, Preview, registry, market, budget, level, playstyle, input files and seed windows. Keep the original score, XML, export, reimport, failures and warnings. Use isolated output paths. Exit with a reproducible manifest and a denominator including failures.
2. **Inventory the catalogue.** Run engine and export audits. Record every build and variant, group identical mechanical profiles and preserve aliases. Group families by the mechanics they exercise. Include different costs, weapons, recovery models, delivery, triggers and defences. Select a typical build, a boundary case and a negative control per interaction. Exit when every variant maps to a profile or a recorded failure and every family has an owner.
3. **Trace one family end to end.** Run the checklist below on representatives and automate it over all variants. Start from the actual imported character. Identify missing evidence and the first layer where actual and expected behaviour diverge. Map findings back to existing rule IDs. Add a hypothesis only for a distinct unresolved interaction. Exit when every source has a disposition, including dormant effects and unmodelled behaviour.
4. **Measure impact and assign work.** Compare fixed builds under verified, estimated and favourable assumptions where supported. Drop each assumption in turn, use matched seeds, test shared prerequisites together and repeat close races on fresh seeds. Measure score deltas, strict pair reversals, winner and top-cutoff changes, and affected distinct profiles. Separate gameplay replay and training results. Mark missing measurements explicitly. The three-score adapter currently covers Comet. Reuse the scoring utilities and add family-specific witnesses before claiming wider coverage.
5. **Research and repair one claim.** Follow the evidence procedure below. Correct the earliest faulty layer, then downstream consumers. Prefer extraction, PoB calculations, bridge, shared engine mechanics and scoring over presentation patches. Check candidate selection, earned configuration, paid rotations, recovery, simulator, archive eligibility, export and Lab. Exit with a reproducer and tests or a precise blocker and next experiment.
6. **Review and integrate.** A separate review checks version applicability, controls, hidden credit and affected consumers. Set the status by the evidence levels above. Never promote a claim based on ranking impact or automatically from a passing test. One integrator merges registry changes and checks conflicting IDs. Re-run the original case, negative controls and all affected families, then the repository test suites. Preserve both results. Failures remain visible.
7. **Re-evaluate the search.** Rescore the frozen cohort first. After the accepted rule changes, run a separate training campaign on matched inputs and evaluate an unseen family with held-out seeds. Keep reference choices out of generation. Compare legality, resource use, build diversity, rank changes and reproducibility. Preserve historical campaigns. Publication is separate.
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

1. Check [the local index and matching installed files](local-game-index.md). The index covers a small part of the client, so read the [installed tables and object files](local-game-index.md#when-the-index-has-no-answer) before estimating a value or calling a claim blocked. Match internal IDs, exact stat set, quality, support, level and units. Save relevant values and provenance.
2. Search official descriptions, patch notes, hotfixes and developer replies. Cross-check wiki histories, databases, forum posts, community experiments, issue discussions, guides and videos. Search aliases, internal names and counterexamples. Follow citations back to their source. Repeated copies count once.
3. For older evidence, establish the original tested patch. Check changes from then through **1.0.0** and onward to the target, including lettered patches and changes to parent systems. Compare old and current fields when possible. Record sources searched, versions, dates and differences. Keep historical results pinned.
4. Treat silence as supporting continuity when the original result was demonstrated, comparable fields and prerequisites still match and there is no contradictory evidence. Record exactly which checks support carrying an existing verified rule forward, and set a new `validation` date and patch. Until then the rule earns nothing on the new patch. Retain its provenance. Older sources alone cannot establish a new verified interaction. A missing changelog, unknown version or contradictory evidence warrants an explicit gap. Prioritise rechecking high-impact carryovers.
5. Reproduce with pinned Preview and engine controls. For uncertain server behaviour inspect existing footage first. Record URL, timestamp, patch evidence, visible loadout, sequence and confounders. Seek both a success and a failed condition. An inaccessible clip, title or description is only a lead.
6. Before proposing a character build, try existing recordings, comparable builds, shared setups and the cheapest controlled test that isolates the rule. If blocked, record what was tried, the remaining question and the minimum capture needed. Continue another task. Never infer disproof from an absent proc.

## Scheduling and handoff

First contain illegal or unearned score credit. Next prioritise winner changes, widespread dependencies and cutoff changes. Then handle local score differences and unresolved coverage gaps. Sort by likely effort inside each group. Batch simple file checks, then isolated probes, then multi-system and gameplay questions. Start a difficult high-impact investigation alongside quick checks. Revisit the oldest deferred claim each batch. Avoid treating an unmeasured mechanism as low impact.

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
Keep unverified credit off. Propose an evidence level, but do not change a
status yourself. Do not retrain, publish or edit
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

Run the checks on completed data as soon as available. If a batch is empty, continue the existing registry queue. Use separate caches and throttle checks if training slows. No status change without the independent check above, and no automatic publication.
