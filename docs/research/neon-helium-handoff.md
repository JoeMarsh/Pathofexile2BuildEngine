# Neon and Helium handoff for Eviscerate

Start in the engine checkout with its local instructions. Give the orchestrator the prompt below. Keep the player folder with the reviewer until generation is frozen. The [operator guide](ninja-audit.md) has the PowerShell commands and report fields. If the Python environment, Preview or reference files live elsewhere, record their locations in a local note.

## Copy this prompt

~~~text
Neon, coordinate a local proof of concept for SC01, Master at Arms using Eviscerate in Softcore. Stop after this family. Read the local AGENTS.md, docs/research/ninja-audit.md and the evidence rules in docs/research/discovery-method.md. Ignore monetary budgets for this experiment. Keep combat costs and all legal requirements. Do not start catalogue training, update dependencies, switch PoB channels, publish, push or open PRs.

Before you start, register 20 consecutive unused seeds and reserve a second untouched window. Use separate contexts. Give the generator only the family ID, seed range, pinned checkout and documented settings. Do not give it this character's gear, player links, passives, supports, old findings or targets. Use scripts/ninja_audit.py generate. Save every failure. Require frozen.json before opening references. Record elapsed time.

After the freeze, ask a Helium reviewer to run review with the five saved SC01 character files. Check each source import, every candidate's legality, independent Preview reload and the full comparison matrix. Compare the highest fitness verified seed and each player's closest structural match. Count distinct seeds and distinct builds. Do not count a forced change as discovery.

Give a separate Helium reviewer the strongest naturally selected candidate without the first reviewer's verdict. Ask for the exact sequence of actions and conditions that pays for its damage, resource recovery and defence. Verify equipment, passives, ascendancy, supports, triggers, skill delivery and timing. Test boss startup from empty resources where applicable, one target with no adds, phase downtime, and clearing separately. Turn each disputed benefit off. Record the observed change and a negative control. Flag effects that rely on kills or assumptions. Never infer uptime from a configuration checkbox.

For each important difference, find the actual preferred option and the original selection or rejection evidence. Use the legal substitution probe, then allow only necessary dependencies. Report the first blocker, what was displaced and the effects on both offence and defence. If traces are missing, mark the decision unobserved. If a probe was not run, mark it untested. Do not invent a reason or call the player wrong based on a single substitution.

Verify uncertain mechanics using the local game index checked against the installed game files. Independently check versioned PoE2 1.0.0 or later evidence applicable to the exact target patch. Record the stat IDs, versions, sources and controls. Treat disagreements, unknown server behaviour and unsupported effects as open. Report the result with the disputed benefit disabled.

Neon, reconcile both reviews by replaying the smallest disputed case. Save the untouched baseline. For a reproducible engine or Preview defect, describe the generic fix and regression test. Keep this first handoff read-only for source files. Do not teach the generator player choices. Report blockers before changing code. If a fix is subsequently authorised, isolate it, test matched seeds in a separate checkout, then use the reserved fresh window with no reference hints. Preserve the baseline and count fixes by component.

Return a short sign-off report with artifacts, commands, actual counts, unresolved mechanics and one next action. Do not proceed to HC03 or another family yet.
~~~

## Completion checklist

- [ ] Record engine and Preview revisions, cache fingerprint, client build, exact patch, Python version, seed windows and worker counts. Confirm no catalogue job or publisher was launched.
- [ ] All 20 attempts accounted for, including failures and repeated layouts. Generator had no player data. Frozen hashes match.
- [ ] Five distinct same-league sources checked. Flag missing, ambiguous or invalid imports. Verify the number of candidate–player pairs equals verified seeds times source count.
- [ ] Independently reload winners and inspect item availability, legal rolls, attribute and level requirements, weapon set bindings, passive connectivity and points, active links, reservations and resource payments.
- [ ] Report the normal fitness winner and each closest seed with its actual differences. Separate organic discoveries, retained alternatives and forced probes. Record the count of independent seeds that demonstrably work.
- [ ] For each material difference record the incumbent, challenger, original evidence, isolated intervention, minimum repair, measured change and first unresolved cause. Distinguish an engine limitation, Preview limitation, source issue, tradeoff and unknown.
- [ ] Check the claimed mechanics against game data and patch-specific evidence. Include a reproducible positive and negative case. Avoid assuming that imported characters or high DPS establish correctness.
- [ ] Report **demonstrated**, **blocked** or **inconclusive** with reasons. A working build must be legal, independently loaded and mechanically explained. Report repeatability separately. Keep every material unknown open.

## Return format

~~~text
Family and revisions
Run folder, commands and elapsed time
Planned / completed / verified / distinct / mechanically demonstrated
Reference imports, warnings and comparison count
Preferred seed, closest seeds, missing choices and observed reasons
Controlled tests, sources, effects and unresolved assumptions
Generic defects by engine or Preview, proposed tests and fixes applied
Verdict, remaining blockers and next action
~~~
