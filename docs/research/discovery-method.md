# How to test one build family

**Assignment for the operator**
Work on one ascendancy, primary skill, league and mode. Show whether the generator can independently produce at least one legal, mechanically similar variant. For every important difference, check access, selection and consequences. Keep the build open while a core interaction remains unexplained. Do not publish, train the catalogue, change PoB channels or move to another build during this procedure.

## Choose the experiment first

For the ranked **20 SC and 5 HC Ninja mechanics audits**, follow [unlimited discovery](ninja-audit.md) and the [Neon and Helium handoff](neon-helium-handoff.md). Start with SC01 Eviscerate. Use the evidence rules and mechanic checks here. Skip the priced commands, market inputs, spending bands and budget matching throughout this guide. Keep all in-game costs and conditions. Stop before making economic or catalogue claims.

## One-command benchmark for priced comparisons

Read [the benchmark rules](discovery-benchmark.md) first. Use this shorter workflow for a first-pass transfer test. The longer paired workflow below isolates changes and reruns the full intervention matrix. Use the same environment and reference file format as step 1. Start with a new run directory. The following example repeats a historical window. Pick a fresh, registered seed range for a blind transfer test.

~~~powershell
$env:PYTHONPATH = "$PWD/src"
$env:PYTHONHASHSEED = "0"
python scripts/discovery_campaign.py "Master at Arms" Eviscerate build/anchor/market-public/economy.json build/anchor/refs build/anchor/repeat-617401 --seed 617401 --count 20 --budget 800 --workers 2 --probe-workers 1
~~~

The command accepts frozen local reference exports. It never fetches a live character or passes references to the generation worker. All declared seeds run, including repeated layouts. If generation has completed and the review stopped, use the same command with `--resume`. Review checks the frozen environment, task settings, prices and seed window. Keep failed seeds in the denominator. The command does not edit the engine or make a release.

For different equipment budgets, replace `--budget 800` with `--ceilings caps.json --per-reference 4` for five players and 20 seeds. Freeze an array of 20 finite positive numbers in seed order. Set each cap to that reference's quoted subtotal plus a documented allowance for missing prices. For synthetic gear, measure the unmodified starting rare plan before ranking and state that this is a model allowance. Save a separate table of target, unknowns, allowance and cap. Only the numbers in the array reach generation. Check that the entire starting plan fits.

Assign consecutive blocks in sorted reference filename order before running. A failed trial keeps its place. With this option, `assigned.csv`, `best.csv` and sampled interventions use those assignments. `comparisons.csv` retains all pairs for exploration. Count players with no accepted trials as failures. Check actual spending after export within the declared band (default 25% either side). Label partial prices as subtotals and never force purchases to fill a budget.

1. Read `outcomes.json` and `codes/archive.json` before using any score. Confirm the application preserved the primary group, gear, passives, bindings, payment and DPS. Check `sources.json` for reference limitations.
2. Read `best.csv` together with `comparisons.csv`, `market.json` and `differences.csv`. The chosen row is the closest structural comparison in its price band. It does not certify performance.
3. Use `inventory.csv` to locate the exact goal. Follow the key into `events.json` for the original decision evidence, `inventory-plan.json` for the full input, and `sample/records.jsonl` for the later substitution. A shared key means the same seed and intervention, even if several players requested it.
4. Read `coverage.json` by category. Separate a whole-build evaluation containing a node from an isolated change to that node. A reason recorded in a local search pass does not apply to the entire generator. Never credit an item-name screen as an exact multi-item test.
5. Use `investigate.csv` as a work queue. The ordering favours gaps recurring across players, then tested cases and seed coverage. Entries can be legitimate constraints or deliberate tradeoffs. Check the first cause before calling one a bug. Use step 5 for intervention and control design. Record the untouched first-pass verdict before fixing anything.

### Spell delivery check

Run `python scripts/discovery_delivery.py <campaign> <separate-output>` after a direct spell campaign. The command tries eligible Energy hosts and repeatable drivers from game data. It requires the native source, active spell, binding, attributes and Spirit to agree. Read `delivery.csv` with the seed JSON. A funded trial has at least one paid payload and no missed payments on the paced schedule. An untriggered host is a failed setup. Neither a single activation nor a high damage snapshot establishes sustained performance.

Compare 60 seconds alone, with utilities, with reserved trigger costs, and six ten-second windows separated by six seconds. This regeneration-only diagnostic uses expected Energy, excludes damage from the driver, and resets partial progress at phase boundaries. It tests a limited driver pool and only reuses freed slots. Reprice any resulting changes and run full legality checks before proposing an alternative. Keep all post-search trials separate from the blind result.

## Starter prompt for a priced comparison

Copy this block, fill in the brackets and give it to the next model with this repository and the run artifacts.

~~~text
Read docs/research/discovery-method.md through step 6. Work only on [ascendancy, skill, mode, league].
Use [run note], [price file], [budget], [seed plan] and [output path].
Start at step [number]. First verify the evidence needed from the previous step.
Keep player files [reference folder] out of generation. Work locally with Preview.
Investigate one unresolved difference at a time, beginning with [category, goal or first blocker].
For uncertain mechanics, follow “Checking a mechanic”. Check the local game database against the installed files.
Cross-check online using only explicitly verified PoE2 1.0.0+ evidence applicable to the target game patch.
Record both checks. A conflict or missing evidence stays unknown. Never infer a version from a page date.
Report what the engine chose instead and why. Quote the search trace or say unobserved.
Test legal access and the paired result independently. Include what changed to pay for the choice.
Fix only a reproducible general defect. No hints, likeness bonuses or named-build exceptions.
Keep failures, rerun controls and return the handoff in step 6 with paths and the next command.
Stop if the inputs cannot be matched or the comparison needs a decision about objectives.
~~~

## What counts as evidence

| Question | Test | What to save |
|---|---|---|
| Can the build legally use the missing choice? | Ask for that choice only. Start with a fixed tree, then allow the smallest legal exchange and necessary dependencies. | First failure, failed prerequisite, repairs, final XML and verified effect |
| Why did the optimiser prefer something else? | Read the original search trace. Identify its stage, shortlist, hard requirements, objective, incumbent, challenger and winner. | Direct evidence with the seed, stage, attempt ID and comparator. Mark missing evidence **unobserved**. |
| Does the choice help on our build? | Substitute it on the final build and compare the exact costs and benefits against the displaced option. | Paired results on the same character including any changes needed to make it legal |
| Does the player actually lose by using it? | Repeat in reverse on the player's intact, verified loadout at comparable spend. | Independent evidence in both directions or **undetermined** |
| Can we discover it? | Generate again without player data, targets or hints. Independently reload winners and retained alternatives. | Separate counts for primary selections, alternatives and forced diagnostics |

A diagnostic success establishes one reachable path under the verifier. A failed bounded search identifies a blocker in that search. Neither proves a universal answer. A difference can be a sensible tradeoff. Never add a reward for matching the player.

### Checking a mechanic

For shared claims, see the [cross-family audit and agent handoff](mechanics-audit.md). Older demonstrations can guide replication and version comparisons. Check the 1.0.0 transition and intervening hotfixes against current evidence before relying on continuity.

Use these checks for a missing or disputed effect, eligibility rule, cost, trigger, timing assumption or surprising result. Keep the evidence outside the blind search.

1. **Identify the target.** Record the exact PoE2 game patch and league separately from the Steam build ID, tree version and PoB revision. A tree labelled `1_0` or a recent upload does not establish a game patch.
2. **Query the [local game database](local-game-index.md) first.** Run `info` with `--steam` against the installed client and use the same check on lookups. Confirm the snapshot matches the target patch. Record the client build, table, internal effect or stat ID, level, quality, units and role. Distinguish the socketable gem from item grants and monster effects. If data is missing, ambiguous or stale, inspect the matching installed balance files or rebuild into a separate database. Preserve frozen snapshots. A missing row does not prove that the effect cannot happen.
3. **Check online independently.** Accept mechanics evidence only for **Path of Exile 2 patch 1.0.0 or later**. Require an explicit game version or a traceable versioned source for the specific claim. Start with official patch notes and hotfixes. Check intervening changes through the target patch, including lettered hotfixes. Do not apply a later change retroactively. A current page, search snippet, league name, guide date or PoB release number alone is insufficient. Exclude PoE1, pre-1.0.0 and unversioned claims. Record the URL, version evidence, date checked and relevant rule. Use poe.ninja for player choices and prices. A popularity ranking cannot establish a mechanic.
4. **Test the rule.** Compare a minimal positive case with a negative control in pinned Preview and the engine. Client stats can establish a value while leaving server timing, hit overlap or sustained uptime unknown. Seek a matching in-game observation for those questions. If the sources conflict or a required check is unavailable, state what remains unknown, show the result without the disputed benefit and keep material gaps open. Never tune the model to make a reference win.

## 1. Freeze the experiment

Fill these fields in a local run note **before** generating. Keep player files outside the search folders.

- Record ascendancy, skill, mode, league, patch, character level, tier, price snapshot date and origin, currency conversion and ceiling. Estimate the cost of the reference unique combinations first. Count both copies, jewels and swap equipment. Record missing prices and approximate rolls. Do not copy the player's inventory into the market snapshot.
- Record the number of seed windows and workers, screening budget, a new held-out seed range, and the objective. Define which mechanics must be present and what counts as a close alternative before viewing the scores. Declare the acceptable cost range and any measurement tolerance. A ceiling alone does not match spending.
- Keep one JSON file per player with a unique stem and fields `url` and `code` containing a PoB share code. Save dates, league, prices and notes separately. Preserve originals, including invalid or incomplete exports. No merging the best pieces of different players into one reference.
- Use an isolated engine checkout with a matching Python environment, installed local Preview and extracted cache. Keep hashes and a reproducible source snapshot including any uncommitted changes. Run all commands from its root in the same PowerShell session. These examples use the local research fixture. Change the input block for another family.

~~~powershell
$ErrorActionPreference = "Stop"
$env:PYTHONPATH = "$PWD/src"
$env:PYTHONHASHSEED = "0"
$python = ".venv/Scripts/python.exe"
function Invoke-DiscoveryPython {
    & $python @args
    if ($LASTEXITCODE -ne 0) { throw "Inspect the last command and its output before continuing." }
}
$asc = "Master at Arms"
$skill = "Eviscerate"
$mode = "softcore"
$budget = 800
$prices = "build/anchor/market-public/economy.json"
$refs = "build/anchor/refs"
$run = "build/anchor/example-01"
$start = 11301
$count = 12
$workers = 2
Invoke-DiscoveryPython scripts/discovery_gate.py pin $run $prices
Invoke-DiscoveryPython -m pytest -q tests/test_dependency_search.py tests/test_variant_goal.py tests/test_discovery_goals.py tests/test_discovery_protocol.py
~~~

Expect a new directory with `environment.json` and passing focused tests. Stop if the cache or Preview is missing. Use the project's setup with `--pob-channel preview` only in the intended checkout. Never update a running campaign. The pin records file hashes and revisions, so keep a copy of the matching source.

## 2. Generate blind and retain failures

The current runner covers the endgame tier, 12 tree iterations and six screening maps. Its first-per-layout sample is deliberately diverse. It does not estimate a population success rate. Only ascendancy and skill identify the build. Neither player PoBs nor specific nodes, gear, supports or repaired candidates may enter generation.

~~~powershell
foreach ($arm in @("blind","control")) {
    $options = @("--mode",$mode,"--seed",$start,"--starts",$count,"--per-layout",1,"--workers",$workers,"--scaling","--budget",$budget)
    if ($arm -eq "control") { $options += "--control" }
    Invoke-DiscoveryPython scripts/discovery_search.py $asc $skill $prices "$run/$arm" @options
    Invoke-DiscoveryPython scripts/discovery_search.py $asc $skill $prices "$run/$arm" --mode $mode --diagnose --budget $budget
    Invoke-DiscoveryPython scripts/summarize_discovery.py "$run/$arm.csv" "$run/$arm"
}
Invoke-DiscoveryPython scripts/discovery_gate.py check $run $prices
Invoke-DiscoveryPython scripts/discovery_evidence.py "$run/blind" "$run/control" "$run/evidence.json"
~~~

Expect identical planned seeds, one numbered JSON per selected seed per arm, both summaries and `coverage.json`. The control disables dependency search. It does not undo all earlier engine changes. For the effect of one patch, also replay the same seeds on the prior source snapshot in a separate directory. Preserve trial failures and timeouts. If a discovery trial fails, inspect its saved error, fix the first general issue and restart in a fresh directory. Avoid silently discarding seeds. Repeating the same seeds checks regressions. Use the reserved unseen seeds to test transfer.

## 3. Verify the finished builds before comparing

~~~powershell
$blind = "$run/blind"
$codes = "$run/codes"
$trials = (Get-ChildItem "$blind/[0-9]*.json").FullName
Invoke-DiscoveryPython scripts/verify_recovery_archive.py $prices $codes @trials --as-saved
Invoke-DiscoveryPython scripts/gap_codes.py $blind $codes
Invoke-DiscoveryPython scripts/discovery_frontier.py $blind "$run/alternatives"
Invoke-DiscoveryPython scripts/gap_matrix.py $refs $codes "$run/matrix.csv"
Invoke-DiscoveryPython scripts/gap_code_comparison.py $codes $refs "$run/differences.csv"
$files = (Get-ChildItem "$refs/*.json","$codes/*.pob").FullName
Invoke-DiscoveryPython scripts/market_appraisal.py $prices "$run/market.json" --skill $skill --files @files
Invoke-DiscoveryPython scripts/discovery_import.py $skill $refs "$run/sources.json"
~~~

Check `archive.json` for identical gear, nodes, links, bindings, sockets and DPS, plus payment when required. Check `imports.json` for matching enabled main links and producers. Alternatives must reload with the same measured score and variant IDs. Count selected seeds × individual references in each matrix. These tools currently require a primary group on set one for the matrix. A set mismatch calls for an explicit, documented conversion or a tool fix. Do not silently merge trees across weapon sets.

Review `sources.json` even when the command succeeds. Compare unreserved Spirit, disabled gear, attributes, source grants, all three weapon sets, quest bonuses and ordinary point counts. The importer rebuilds a solo configuration and discards unearned conditions. A grant narrower than the original set binding must be reported. Keep affected references available for structural comparisons, mark their performance inconclusive, and document any repair separately. Continue structural testing only after recording this limitation.

## 4. Ask for every missing choice and compare it to the winner

~~~powershell
$diag = "$run/diagnostics"
$inputs = @($blind,$codes,$refs,$diag)
Invoke-DiscoveryPython scripts/discovery_diagnostics.py @inputs --prepare
Invoke-DiscoveryPython scripts/discovery_preferences.py $blind "$run/history" $diag --trace-only
Invoke-DiscoveryPython scripts/discovery_diagnostics.py @inputs --limit 1
Invoke-DiscoveryPython scripts/discovery_diagnostics.py @inputs --workers $workers
Invoke-DiscoveryPython scripts/discovery_preferences.py $blind "$run/review" $diag --market "$run/market.json"
~~~

The first command writes `plan.json`. Confirm every pair is present. The history command records the actual selection evidence without running more simulations. Next, the single paid smoke test should produce one record in `records.jsonl`. Inspect it before resuming pending work with the workers command. Use one writer per directory. With unchanged inputs use `--report-only` to rebuild the ledger or `--retry-errors` to retry exceptions. A blocked intervention is a result. If inputs or code change, use a new folder. A separate `--mode screen` run can check import only and cannot be counted as paid verification.

- The plan includes shared and one-sided features, exact passive IDs, set differences and extra slots. Targeted substitutions cover named primary passives, ascendancy, variants, skills, individual main supports, full link groups, weapons, pairs, gear and jewels. Travel IDs and engine-only extras are recorded for inspection. They are not all isolated interventions. Compare role, set, allocation cost and path before treating different travel nodes as a failure.
- The journal stores one result per distinct intervention. The ledger repeats it for each relevant reference. Count both, and never count repeated rows as independent tests. The paired report writes `preferences.csv`, `decisions.json` and `summary.json`. Join by `key`. The observed trace describes the actual search. The paired numeric columns describe a later experiment. Always label the two separately.
- Check the exact displaced slot, support, tree branch or reservation. Review `repair`, `permission`, `path` and `evicted` in the journal. No direct replacement recorded means the comparator is the whole saved build. Missing price evidence stays unknown. Item quotes are by slot and can be partial. Interventions test mechanics and can exceed the original training budget.
- For a missing trace, add instrumentation at the relevant filter, shortlist or comparator. Repeat the same seed and verify the result is unchanged. A later improvement does not prove a historical ranking error. A hard EHP floor is distinct from a score weight. For the current ascendancy pass the candidate must first meet baseline EHP, then higher witnessed DPS wins, then EHP, then actual unused life recovery. Exact ties keep the incumbent.
- For a changed resource source, check the ordering of the passes. A main support can lose on an earlier rotation and win once setup speed or recovery changes. In eligible trials inspect `discovery.dependencies.setup_links`, `setup_rescreen.ranks` and `setup_rechecks`. The rank table records the native screen, replacement slot and net quote. Paid checks compare the whole cycle on the new loadout. Report both and distinguish an untested slot from a rejected support.
- Always check **what got replaced**. A support can be a good addition but lose when it displaces the wrong link. For a changed setup the current search takes up to five distinct main-support challengers from the native screen, then tries its best paid improvement in the other screened, affordable and unlocked slots. Find `slot_recheck` in the log. This is a bounded search. It never proves optimality among all possible link sets.
- `review_alternative` flags an improvement in at least one of DPS and EHP without a loss in the other. Inspect cost, timing, utility, clear, defence, uncertainty and realistic acquisition before recommending it. `tradeoff` needs the objective stated. `same_measured_values` can hide an unmodelled effect. `unobserved` cannot be interpreted as a deliberate rejection.

### Read the decision evidence

Use the original `blind/<seed>.json` and `events.json` before reading the intervention results. Start with `coverage.csv` for one row per comparison. Use `assigned.csv` to restrict the rows to each seed's preassigned player. The full inventory compares each seed with every player for diagnostics. Never count those extra pairs as blind successes.

- `selection.synthesis` records the generated equipment before ranking. Check the requested and actual weapons, tier, base scores, level and special exclusions, then compare with `final_items`. A named preference can bypass numeric ranking. `base_screen` covers the base only. `synthesis_only` includes fixed templates and layouts without an offhand. Neither shows that an exact player item was priced or rolled.
- `partner_routes` records producer and consumer matches. `graph_only` means the search has no direct utility comparison for that goal. A missing edge can hide defence, movement or reservation value. `component_or_inventory` can include a support from a larger combination. Keep all four limited categories separate from `unobserved` and from actual trials.
- For a support, inspect `screens[].damage`, `stack`, `damage_winner`, budget checks, mana trials and final links. Independent stacks should start at the unlinked score. Exchanges compare against the whole incumbent. An accepted addition can lose to a later branch. Compare the binding threshold and the final winner before describing a rejection.
- Inspect `selection.spell_delivery.trials` for host, driver, active links, payment, phase breaks and reimport. A funded payload under expected energy is only a screen. Unverified event timing, manual activation or life payment must remain explicit.
- For debuffs, inspect `refresh_comparison` when present. Compare both complete searches, payment, EHP, combined fitness and the winning reason. Check `dependencies.refresh_links` on both the winner and the rejected search to see whether links transferred. A skipped comparison has no measured winner.
- For persistent minions, inspect the gain, first cap time and pre-cap stacks on the single-support screen. Verify how many actors survive and maintain contact before extrapolating that estimate. An opening ramp is not a continuous boss average.

Report direct paid trials, preliminary screens, limited evidence and unobserved decisions separately. Retain the previous evidence categories when comparing across revisions so that adding context cannot be mistaken for closing an optimisation gap.

## 5. Isolate and repair the first cause

For a suspected mechanics error, complete [the evidence checks](#checking-a-mechanic) before changing a rule.

Example for a selectable ascendancy effect. Use the effect name or ID from the current comparison. These commands never change generation.

~~~powershell
$effect = "Abundance"
$players = (Get-ChildItem "$refs/*.json").FullName
Invoke-DiscoveryPython scripts/variant_knockout.py $effect $skill "$run/knockout.json" @players --points 8
& $python scripts/variant_goal.py $effect "$run/fixed" @trials --freeze-nodes
Get-Content "$run/fixed/report.json"
& $python scripts/variant_goal.py $effect "$run/exchange" @trials
Get-Content "$run/exchange/report.json"
Invoke-DiscoveryPython scripts/compare_variant_goal.py $blind "$run/exchange/report.json" "$run/choice.csv"
~~~

Use the actual tier's ascendancy allowance. The knockout removes the whole choice from a player tree, proves absence, then checks restoration. It requires a single tree containing that choice. Use only applicable files. A nonzero goal return can mean a deliberate blocked test. Inspect the report for every seed. Use `--lock` with a node ID as a negative control. A missing report or exception is a tool failure.

Read `choice.csv` alongside the late pass in the trial JSON. The winner can be an edit to another branch. The preferred column describes what the forced edit displaced on the finished build. If those differ, report both. If the late choice was retained as an alternative, check its ID and actual effect in `alternatives/frontier.json` before counting it. Never treat a recorded loss as a statement about a different final loadout.

| First observation | Next action |
|---|---|
| Choice absent from game cache or grant missing | Check the game data and native Preview on a minimal example. Verify the selected effect, source, set and gem ID. |
| Native calculation wrong with a legal minimal build | Add an isolated Preview regression test and patch the underlying calculation. Keep an upstream change separate and narrowly scoped. |
| Native result correct, engine differs | Check extraction, eligibility, generated spec, costs, simulation, XML and archive reconstruction in that order. Fix the first divergence. |
| Legal only with a complementary change | Test the missing source, travel, attribute, weapon permission, reservation or recovery separately, then in combination. Preserve necessary skills. |
| Legal but never tried | Check exclusion, shortlist, search radius, cap and ordering. Log the first skipped step and add a generic exploration rule only if evidence warrants it. |
| Tried and lost | Compare against the actual winner at that stage. Re-test on final gear. Record the binding threshold or first differing score, and any benefit the score omits. |
| Apparent player mistake | Test both directions at matched investment and realistic uptime. If either side cannot be validated, leave it open. |

For a generic fix add a positive test, a negative control and an unrelated synthetic case. Do not hardcode the pilot's names, items or IDs into search. Rerun the failing intervention and the blind and control arms from step 1. Check the fix against fresh seeds. Never promote a diagnostic build as an organic selection.

## 6. Stop and hand off

Advance only when a comparable variant emerges repeatedly without hints, the main interactions and legal costs are demonstrated, and each material difference has a measured explanation or an explicitly accepted tradeoff. Six screening maps do not prove survival. A broken import, unobserved critical decision, unknown key cost, missing mechanic or unmatched dependency keeps the family open. A one-off discovery is evidence of access, not reliability.

Copy this handoff into the run folder and fill in every field. Use **unknown** where the evidence ends.

~~~text
Family, league, mode, level, objective, acceptance criteria
Engine, Preview, cache, prices, seeds, source snapshot and run path
Control and blind counts, failed seeds, archive and XML results
Closest individual reference and comparable spend including missing quotes
Primary selections, retained alternatives and diagnostic-only successes
For each gap
  Reference choice and preferred option, seed and weapon set
  Trigger, provider, cost, displaced pieces and eligibility
  Target game patch, client build, database freshness, table, effect ID and value with units
  Online URL, explicit PoE2 patch evidence (1.0.0+), date checked and applicability through target patch
  Positive and negative controls, disagreements, missing evidence and conservative result
  Observed stage, attempt ID, winner, binding rule or unobserved
  Controlled substitution, signed changes, uptime and uncertainty
  Reverse test, conclusion and evidence file with key
First remaining blocker, responsible layer, exact reproduction command
Patch, positive and negative tests, transfer test and regression results
Decision to advance or stay, and next untested seed window
~~~

## Stopping rule for a reference difference

Accept a different solution when the optimiser could legally consider the reference choice, the relevant mechanics and costs are represented, and controlled substitutions show an advantage or an explainable tradeoff under the same objective. Include complementary changes when the choice needs a different affix, passive, resource source or other link. Keep alternatives within plausible measurement error as ties. Record which direction was tested. A win on generated gear only explains the generated character. A claim about the reference needs the reverse test on the reference gear, including dependent changes. Keep unresolved cases visible and avoid rewarding exact imitation.


### Reproducing a missed support combination

Use this after scoring a frozen run. Choose one pair with different equal-length main support groups. The command keeps their shared supports and tries every equal-size subset of the remaining supports drawn from both groups. It checks each result from the same saved build with resource payment and reimport enabled. It tests one ordering per set. A changed order or new equipment is a separate experiment. Check the original group as a negative control and retain the full alternative as a positive control. Verify cost separately for these diagnostic changes.

~~~powershell
python scripts/discovery_link_ablation.py build/anchor/holdout-617401 build/anchor/market-public/economy.json 617409 sc1-4 --workers 3
~~~

Use the frozen source and a fresh copy without an existing `links-<key>` result folder. Compare the best legal single replacement against the full alternative. Inspect the removed support and cost. When one placement fails, try the same incoming gem against other eligible slots before concluding a new mechanic is missing. This experiment uses a reference after the fact. Never count its improved result as a discovery. For the later generic retry use the newer source and a new output directory.

~~~powershell
python scripts/discovery_retry.py build/anchor/holdout-617401 build/anchor/market-public/economy.json build/anchor/retry-repeat
~~~

The retry reads only accepted builds and search settings. It skips any case where a selected replacement changed the saved baseline, checks that the original shortlist and initial results repeat, and preserves every earlier result. Keep its replay figures separate from the first-pass score. See [the dated example](discovery-holdout.md).
