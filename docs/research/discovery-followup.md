# Three follow-up discovery checks, 18 December 2026

All three remain open. We can reproduce the engine's saved builds. We cannot yet reproduce the individual player setups at comparable investment. These are repeat experiments on previously surveyed families. Keep the [first results](discovery-first-transfer.md) intact and exclude these repeats from the unseen-family score.

## Protocol

Follow the [operator guide](discovery-method.md#one-command-benchmark). Use Conquerors of Wraeclast softcore, level 95, 12 tree iterations, six screening maps, no inherited layouts, hash seed zero and Preview `6beb54ecd`. All 60 final codes were checked on the locally installed engine `509fb13e`. Generation was pinned separately for each family while repairs proceeded. Later archive checks never rewrote the frozen scores.

| Ascendancy and skill | First seed | Workers | Generation hash prefix | Replayed | Distinct | In spending range |
|---|---:|---:|---|---:|---:|---:|
| Stormweaver Comet | 618401 | 8 | c593752f5 | 20/20 | 18 | 6/20 |
| Infernalist Ravenous Swarm | 618501 | 4 | 6150461ce | 20/20 | 8 | 0/20 |
| Lich Essence Drain | 618601 | 4 | af9bf866f | 20/20 | 13 | 0/20 |

Freeze five reference exports per family. Assign four consecutive seeds per player in sorted filename order with `--per-reference 4`. Supply `--ceilings` with a numeric list only. The 10:10 UTC market snapshot used 250.2 Exalted Orbs per Divine Orb. The target is the priced subtotal in the original player export. Add a seed-specific reserve equal to the first synthetic rare plan before ranking. Reappraise the final exported equipment and paid supports independently of the training estimate. Never count the reserve as an observed price.

| Skill | Player targets in order, divine orbs | Model reserve range |
|---|---|---|
| Comet | 511.61, 526.42, 12.92, 390.74, 630.48 | 78.8 to 79.9 |
| Ravenous Swarm | 228.32, 7.80, 283.77, 87.68, 227.86 | 72.1 to 73.2 |
| Essence Drain | 583.83, 633.12, 556.01, 10.89, 18.66 | 68.9 to 71.1 |

All players have unquoted rares. Six engine results were within 25% of the assigned subtotal for two Comet players. Another 49 fell below the range and five lacked a positive subtotal. No full investment match can be certified. Do not select a different player after viewing the output.

## Findings

**Comet.** Four references triggered their spell. All generated builds used direct casting. The two in-range player comparisons had 31% and 39% structural overlap under the benchmark score. After generation, the [delivery check](discovery-method.md#spell-delivery-check) funded five of 263 host alternatives across two seeds. Each paid for one to four procs per minute. Only one achieved even a single proc in the phased test. Fourteen direct controls funded all modeled utilities, four missed payments and two needed life-cost modeling. A post-search probe cannot count as organic discovery.

Two archives initially lost nodes because export promoted an offensive notable with an incidental attribute to the shared tree. The correction retains the tested branch, including its attribute restriction. Both sets passed independent active-skill checks. Six proposed partner support lists contained a link absent from the verified group. New archives build this summary from the final links. Frozen trials retain the original fields. Rechecking all 116 active weapon sets found no disabled equipment or negative attribute or Spirit margins.

**Ravenous Swarm.** All 20 selected Feeding Frenzy II and acquired two free skeletons through their sceptre. Eleven met the single-minion sustained Armour Break gate. Initial skeleton count alone cannot guarantee continuous Offering uptime. Two player snapshots lacked captured monster identities. In five generated controls replacing Chaos Attunement with Rage III lost 7.0 to 8.6% at zero minion Rage and gained 14.7 to 16.5% at 30. Both extremes are sensitivity tests. Resolve per-minion lifespan, contact and Rage before ranking these supports. The secondary army and ascendancy grants remain material differences.

**Essence Drain.** Seven initial budget failures came from a paid secondary link. Checking the combined support allowance before selection recovered all seven. A subsequent refresh-cost test stopped treating repeated casts as necessary for a renewable debuff. On the same seeds one gained damage, 14 were unchanged and five lost damage. Four of those five gained effective health. Seed 618609 lost 6.9% damage and 20.1% effective health and warrants a retained-alternative test. Seed 618620 improved from 337,906 to 415,748 simulated DPS. Under the bounded 60-second debuff, curse and totem model, 16 of 20 exceeded the assigned player snapshot. All four assigned to the strongest player fell short. These numbers omit extra damage sources and cannot establish superiority at equal cost.

## Evidence and limits

The installed executable contained the 1.0.0c tag. Steam changed from build 27464856 to 27491293 during testing. The 215 extracted tables matched byte for byte. Using the same reader on both snapshots gave identical indexed records and relationships. Keep these snapshots and the reference codes local. [The 1.0.0 notes](https://exiledata.com/notes/1.0.0) and local skill data agree on 127 base Armour Break at gem rank 20. Preview had used a higher built-in minion skill rank. The other Preview changes corrected newly granted minion counts, the actor gaining Rage, the above-90%-mana condition and the first Dark Effigy projectile. Review any future upstream proposals independently.

Separate source evidence from measured outcomes. Original decision logs were absent for 8,550 of 18,390 differences in the full cross-comparison. We tested 139 individual interventions on preassigned pairs, including 99 verified and 40 blocked. A verified swap can be worse, unaffordable or dependent on an unmodeled condition. The next priority is to retain and compare competing delivery, gear and support packages at the same investment, with explicit reasons for elimination.
