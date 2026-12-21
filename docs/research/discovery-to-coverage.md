# From discovery trials to mechanics coverage

Follow the [mandatory coverage workflow](mechanics-audit.md#required-coverage-workflow-for-every-change) throughout. Feed the frozen review below into `python scripts/mechanics_coverage.py report --review <review.json>`. Use the same input for agent claims. Update existing rule IDs and their system cells. Discovery observations, generated reports and temporary assignments cannot award credit.

Use this handoff after a package campaign or a comparison of search policies. Its purpose is to turn observations into reproducible checks for the next agent. It does not grant training credit, change the live campaign or publish builds. The durable claim record remains [verified_interactions.json](../../src/poe2_engine/verified_interactions.json). Generated reports, claim assignments, raw builds and captures stay in the private run folder.

Start with the [pilot measurements](package-benchmark.md) for a worked example. Use the report's `log_path` and `log_line` to retrieve a complete example from its original snapshot.

## 1. Freeze the experiment

The campaign owner pins the engine, Preview, patch, extracted game index, evidence registry, caches, economy, budget, build mode, search policy, seed window, worker limits and time allowance. Record which caches were missing, rejected or regenerated and the cost of preparing them. Keep each policy, seed and archive partition in its own directory. Never replace inputs under a running worker.

For an active campaign use [the snapshot procedure](mechanics-audit.md#rolling-overnight-checks). Review a stable copy of each archive and a copy of its complete discovery log records. Retain byte counts and hashes. If the last line is incomplete, defer it and reconcile after the writer finishes. Keep failures and interrupted attempts in the denominator. Avoid counting the same prefix again when reviewing a later snapshot.

## 2. Collect leads

Run these PowerShell commands from the engine checkout with the matching local Preview and frozen game index. Supply a private snapshot directory containing the completed `*.discovery.jsonl` files for **one** policy and seed window. Keep independent search, prior-winner replays and held-out data separate.

~~~powershell
$env:PYTHONPATH = "$PWD/src;$PWD/scripts"
$env:POE2_POB_ROOT = "$PWD/vendor/PathOfBuilding-PoE2"
$python = ".venv/Scripts/python.exe"
$snapshot = Read-Host "Private snapshot directory"
$index = "build/game-index/game.sqlite"
Get-ChildItem -LiteralPath $snapshot -Recurse -Filter *.discovery.jsonl
& $python scripts/training_review.py $snapshot --db $index --output "$snapshot/review.json"
& $python scripts/combo_hypotheses.py --db $index --tier 2 --json --top 1000
~~~

The review tool also accepts explicit log paths. A rule match is a lead from a trial, possibly a failed attempt, grant or removed partner. Multiple references in a trial can describe the same interaction. Compare distinct affected arms and profiles alongside attempt counts. Check representative seeds and verification questions against the registry directly. Treat an absent trace as missing instrumentation. A policy that wrote only an archive or `trials.jsonl` has no equivalent per-attempt mechanics trace.

Before dividing the work, reconcile `attempts` with the completed and failed episode counts. Inspect `missing_inventory` and any `inventory_error` observations first. Record the registry hash and `index_available` with each report. Treat `attempts_with_leads` as a measure of exposure. It will rise if the same build is tried many times. Use `rules[].examples` to start replay and return to the full logs for cases beyond the sample. Use the source path, run and episode together to identify a trial across resumes. If the archive does not retain a trial, replay with its original seed **and** saved inputs, including parent and donor state where applicable. Mark a case unreproducible if those inputs are unavailable.

## 3. Measure the missing work

Use these separate denominators before assigning work. A high percentage in one row cannot close another.

| Question | Denominator | Evidence required |
|---|---|---|
| Was search broad enough? | Every eligible skill and host in each tier, style and control mode | Attempt count, distinct concepts, hosts and verified completions. Include zeroes from enumeration. Record why a legal alternative could not run. |
| Did the intended package survive? | Every requested concept, including rejected and mutated descendants | Compare proposed, equipped, enabled, witnessed and retained sources. Check links, utility, partner, gear, node bundle and both weapon sets. Separate unsupported proposals from weak legal results. |
| Was each mechanic exercised? | Each applicable claim and context across the catalogue, grants and discovered candidates | Inspect the specific source, prerequisite, target, cost, timing, trigger order, uptime and outcome. Include map, rare, boss, cold start, sustained use and recovery where applicable. |
| Does it transfer to users? | Every exported variant, including failures | Match the saved build, PoB reimport and encounter replay. Group identical profiles for expensive checks while retaining every alias. Inspect changed leaders individually. |

Build the inverse lookup from rule ID to affected variants in local analysis. Inspect both search winners and discarded alternatives. For effects absent from the registry, search existing aliases and hypotheses before proposing a new claim. A missing provider, a deliberately disabled effect, a failed probe and a demonstrated non-interaction require different dispositions.

## 4. Dispatch the next batch

The coordinator owns one frozen batch. Assign each agent a rule ID, affected profiles, representative seed, positive case, negative control, unresolved question and a bounded test. Use separate worktrees and caches for edits. Only the integrator writes merged evidence records. Existing [mechanics audit](mechanics-audit.md) and [single-family protocol](discovery-method.md) govern evidence and discovery experiments.

1. **Search agent.** Reconstruct the candidate path from eligibility through compatibility, selection, mutation, verification and retention. Check missing trials and hard exclusions first. If a candidate was never tried, run a separate targeted diagnostic and keep it out of the blind results.
2. **Evidence agent.** Start with extracted skill IDs, stat sets, level, quality, actual links and stat IDs. Check official wording and changes through 1.0.0 and the target patch. Follow wiki and community references to primary evidence. For disputed timing or server behaviour seek patch-matched footage with timestamps and controls before requesting a new character. Record inaccessible evidence and confounders. Patch-note silence can support documented continuity of prior evidence only under the [carryover checks](mechanics-audit.md).
3. **Engine agent.** Isolate the first discrepancy in extraction, Preview calculation, bridge, earned configuration, paid rotation, simulator or export. Replay the same character with and without the prerequisite. Try a legal replacement of comparable cost. Preserve costs, setup time and conflicts across packages. Test that missing or unknown prerequisites cannot add credit. Fix shared mechanics before presentation.
4. **Reviewer.** Reproduce on fresh seeds or a distinct profile. Check plausible contrary explanations and every affected consumer. Return the evidence, exact commands, tests, before and after measurements, residual assumptions and the next smallest experiment. A blocked agent records the blocker and continues an independent claim.

Prioritise unsupported positive credit and legality failures first, then changes to winners, repeated failures across many profiles and cheap checks that unblock other work. Reserve time for low-exposure and blocked claims. Where a validated sensitivity adapter exists, compare verified, estimated and potential scenarios on fixed builds. Else report impact as unmeasured. Never promote a hypothesis because of a large estimated gain. Keep disproved interactions blocked.

For example, separate a wall skill that never received a second host from a case where its partner was pruned. For the latter, replay the fixed pair, partner-only change, support-only change and joint change. Hold gear, passive allocation and encounter seeds constant when legal. Compare paid cycles, mana and life waiting, setup time and survival. An improvement in the joint case does not identify which individual change caused it.

## 5. Close or resume

The integrator reconciles duplicates, records open questions under existing IDs and routes genuinely new unresolved interactions to the registry as hypotheses. Require independent evidence review for changes to verified status. Until then, only verified interactions may earn credit. Keep ordinary direct PoB stats distinct from conditional claims. Recheck affected builds on frozen inputs, then repeat discovery in a new campaign if decisions could change.

Use the [package comparison plan](trainer-package-discovery.md) for budget-matched comparisons and the [blind benchmark](discovery-benchmark.md) for unseen families. A short fixed cohort tests integration. It cannot establish full coverage. Keep one blind family active at a time. Include unsuccessful seeds, preparation cost, CPU time, wall time, peak memory, verified quality, missed controls and unique discoveries from independent search. Report lost builds as well as gains.

Before changing defaults, require reproducible legality and resource checks, no new unverified credit, explained differences on export and reimport, and the agreed coverage and performance gates. Run the complete engine suite and reproduce any parallel failures serially. Keep affected recommendations back when evidence remains insufficient. Report uncovered families and unresolved rule IDs with the next action. Archive the prior release for rollback. Publishing is a separate authorised operation.
