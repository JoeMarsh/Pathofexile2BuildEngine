# First transfer checks, 18 December 2026

These three families were in the earlier catalogue survey. They test transfer and are excluded from the unseen-family score. All three still have open questions. An exact archive replay checks reproducibility. It cannot certify a player match, sustainable damage or a price estimate.

## Frozen run

Public engine `26d8eb1b`, local Preview `115eae0e1`, tree `1_0`, Conquerors of Wraeclast Softcore, level 95, 12 tree iterations, 6 screening maps. The market snapshot was taken at 10:10 UTC on 18 December 2026. Each run used three workers, 20 seeds, one starting layout and no inherited player build. Budgets were chosen before individual player appraisal. That limited the comparisons. The runs predate the stricter [source checks](discovery-method.md#checking-a-mechanic). The observations below concern this software and this sample. Verify game rules separately before changing mechanics.

| Family | Seeds | Divine ceiling | Original result | Verdict |
|---|---|---:|---|---|
| Stormweaver Comet | 618101 to 618120 | 200 | 20 generated, 0 exact replays | Technical failure |
| Infernalist Ravenous Swarm | 618201 to 618220 | 150 | 20 generated, 0 within budget | Failed |
| Lich Essence Drain | 618301 to 618320 | 150 | 20 generated, 17 exact replays, 4 distinct | Unresolved |

Use the [one-command procedure](discovery-method.md#one-command-benchmark) with the matching seed, ceiling and worker count. Use a new directory for changed code. The run IDs are `sc-618101`, `swarm-618201` and `run-618301`. Individual player exports, traces and local databases remain outside Git. A new market or player snapshot is a new experiment.

## Why the first runs stopped

- **Comet.** Four of five primary references used Comet inside another skill group. The direct-cast comparison added four targeted players to the one direct primary and found no price match. Eighteen strict DPS comparisons differed by less than half a point. Seeds 618106 and 618117 differed by 20,287.69 and 33,681.01 because the trainer weighted Sniper's Mark uptime while the comparator used an active-state snapshot. Five restores also gained a support. Only four generated builds could pay every main cast in a 60-second regeneration-only check. All 20 paid for six 10-second windows with six-second gaps. Utility costs and hosted trigger fuel remain open.
- **Ravenous Swarm.** A support priced at 157.70 divines got through selection. The final gate correctly rejected totals of 221.86 to 229.55. All five player groups contained Feeding Frenzy II and Rage III. The game-data compatibility test accepted them but later filters removed them before measurement. Investigate minion eligibility, Spectre identities, Offering prerequisites and conflicting Armour Break flags. None of the five player imports supported a clean end-to-end comparison.
- **Essence Drain.** Reloading 618301 added Profane Ritual and reloading 618307 and 618310 added a support to Dark Effigy. None of 85 candidate and player pairs met the cost rule. Of 31 distinct interventions, 24 verified and 7 were blocked. Some 2,185 of 4,881 differences lacked original selection evidence. Isolating Wither buildup on the 17 clean replays lowered median modeled damage by 16.5% over 10 seconds and 6.2% over 60 seconds under the tested assumptions. Verify aura timing, initial stacks and combined dependencies before drawing gameplay conclusions.

## Separate repair checks

1. Repeated all 20 Swarm seeds with the same task inputs and frozen market. Pricing paid supports against remaining funds before selection brought all 20 within budget at 110.73 to 127.16 divines. The optimiser selected the same alternative main support group each time. This does not resolve minion eligibility or validate its buffs.
2. Rebuilt archive entries from the saved final specifications, then reloaded the entries without supplying those specifications. Preserving verified auxiliary groups and comparing the same weighted Mark states at the same precision restored exact links, gear, nodes, bindings, sockets, XML verification and DPS on the 20 Comet, 20 Essence Drain and 20 revised Swarm cases. A reconstruction from a retained specification cannot rescue an old archive whose original links were lost.
3. The four-episode cold start tried one archetype twice and retained only two. Scheduling distinct choices first exposed a third eligible build and a curse rejected for a damage mismatch. Removing only the rejected optional curse and rerunning verification allowed all four through. Reproduce with `python -m pytest -q tests/test_engine.py::test_day0_all_skills_factorized_bandit_and_tree_crossover`.

Retain the original outcomes. The next comparison needs verified patch evidence, player-specific cost ranges, accurate imports and tests of the remaining mechanics. Do not count diagnostic replays as fresh blind discoveries.
