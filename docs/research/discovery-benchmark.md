# Blind discovery benchmark

Keep one family active at a time. Use [the operator guide](discovery-method.md) to investigate any failures. The unit of transfer is a previously unseen build family. New characters or new random seeds from an already investigated family test repeatability only. Keep the first frozen result even if the build improves later.

## Evidence for new runs

Record the exact PoE2 game patch. Apply the [mechanics evidence checks](discovery-method.md#checking-a-mechanic) before crediting a disputed interaction. Check the local game database against the installed files and verify online claims against **PoE2 1.0.0 or later** for the target patch. Mark unsupported claims unknown. Keep the historical runs on their original pins.

## Rules recorded before reading the holdout results

- Use every seed in the declared window exactly once. Record the full denominator, including failed search, export, reimport or timeout. No player data or player-specific gear enters the search. No rematching prices from the results.
- Holdout 617401 through 617420 uses Softcore Master at Arms and Eviscerate, the endgame tier at level 95, 12 tree iterations, 6 screening maps and the existing 800 divine ceiling. It uses the frozen Conquerors market and five individual references. This measures the current search. A matched control is needed for causal claims about individual changes.
- For each player, compare all verified primary discoveries individually. Score structural similarity as the mean of four equally weighted categories. Use the mean of notables and keystones for the primary tree, the mean of notable and effect choices for ascendancy, the mean of weapon types and primary uniques for gear, and the mean of main supports and active auxiliary skills for skills. Each component uses twice the shared count divided by both counts added together. Omit empty components on both sides. Report raw counts and additional swap overlap. Select the most similar eligible candidate in the cost band. Break ties by smaller cost gap then by seed. When none qualify, label the nearest priced case as out of band. Do not select by DPS.
- Treat a difference within 25% of the player's observed priced subtotal as a provisional match only. Use the same price snapshot and appraisal rules on both sides. Require positive subtotals. Display unknown rare and other item counts. Unpriced gear and unknown exact rolls prevent certification of equal total investment. Retain the engine's own estimate separately. Flag an unknown non-rare cost even inside the band.
- Count a measured search decision only when a stage recorded a relevant trial, filter, or shortlist. Distinguish evidence about an individual component from a decision about the full combination. Log distance exclusions separately from scored alternatives. The absence of an exact rare or linked group in the output does not establish a rejection. Never count a later substitution as an original search decision.
- For the bounded diagnostic pass select one missing goal per major category for each best match, ordered by recurrence across distinct reference characters, then by name. Deduplicate identical interventions. Save the complete difference inventory and preserve every untested row. The goal pass must never alter the frozen search.
- A zero-fix success requires a verified legal variant satisfying the family's declared mechanics and comparable cost, with no critical unexplained difference. Require a second independent seed before claiming repeatability. Do not infer success from a structural similarity threshold. Preserve unknown or incomplete results in the denominator of attempted families. Technical failures must be reported separately.

## Transfer queue

Use Stormweaver with Comet next to test spell damage, resource payment and casting. Follow with Infernalist and Ravenous Swarm for minion scaling and then Lich and Essence Drain for damage over time. These families were touched by the original catalogue audit. Treat them as transfer checks and exclude them from a strictly unseen-family success rate. Reserve genuinely untouched families before seeing their comparisons.

Record a fix once per independent reproducible cause, even when it needs multiple commits. Split engine, native Preview and diagnostic-only changes. Record zero explicitly only after completing a frozen attempt. Do not convert an unmeasured pilot count into a zero. The primary metric is first-pass zero-fix successes divided by all previously unseen families attempted. Track repeatable successes, unresolved cases and fixes per family separately.


### Keeping score

Use [the transfer ledger](discovery-transfer.csv) and run `python scripts/discovery_scorecard.py`. Register the ascendancy and primary skill once, regardless of league or mode. Choose `unseen` only if the family was never used in development, tuning or validation. Reserve the seed window and write down the required mechanics, cost evidence and disqualifying gaps in the linked record before generation.

Start at `planned`. On the first attempt change that to `unresolved` until reviewed. Use `technical` if the test itself failed, `failed` for a completed miss and `passed` only when the frozen build meets every requirement above. Preserve that first outcome even after repairs. Count independent qualifying seeds from that first run. The scorecard reads the reviewed verdict, so link the evidence. Write any later successes in the report. Record each underlying fix with its reproducer there and enter the counts in the ledger. Leave unknown counts blank. A missing rate means no unseen family has been attempted. See [the pilot report](discovery-holdout.md).
