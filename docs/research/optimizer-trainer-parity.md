# Comparing the optimizer with the trainer

For a player import, keep the target skill and ascendancy fixed. The normal import pass can retain useful gear and passive choices. With a complete overhaul and `search_policy="hybrid"`, a separate trainer episode explores a fresh package for the same host. Locked gear, partial optimization and respec constraints exclude that extra search. Native `mode="full_upgrade"` is a dedicated trainer search. It uses hybrid discovery when given multiple episodes.

The trainer runs with an isolated archive. It passes the exact loadout to PoB for export. The optimizer skips unverified results, failed hardcore stress tests and disabled equipment. It reprices the XML, checks for regression against the import and compares eligible finalists using joint fitness. Inspect `trainer_search.status` and `trainer_search.selected` separately. A verified candidate may still lose on final comparison. The displayed engine score and the trainer's joint fitness measure different things.

## Repeatable check

Pin the same Preview revision, game data, economy, skill, ascendancy, character level, budget, playstyle, seed and tree iterations. Run one fresh package episode in its own directory.

```powershell
python scripts/benchmark_packages.py --root build/parity/trainer --policy packages --seed 42 --skills "Shield Wall" --ascendancy "Smith of Kitava" --iterations 40 --episodes 1 --timings
```

For the corresponding level 95 softcore import, run `optimize_pob_xml` twice with `rng_seed=42`, `tree_iterations=40`, all five optimization toggles enabled and `unlock_keystones_ascendancy=True`. First use `search_policy="current"`, then `"hybrid"`. Compare the trainer contender's partner, DPS and fitness with the standalone result. Independently decode the returned PoB and inspect its active groups. Keep private import codes and generated artifacts out of Git.

## Native spot check

Preview `bc8bf09e0`, Standard fallback prices, Smith of Kitava with Shield Wall and Stampede. The original scored 35.1 at 77,133 DPS. Both optimizer runs returned Shield Wall with Sunder at 53.7 and 410,315 DPS. The hybrid contender matched the standalone trainer at 392,050.06 DPS and 50.62 fitness. The import pass won. Runtime increased from 163.4 to 295.2 seconds. One paired run provides a functional check. It cannot establish an average quality gain or throughput cost across builds.

One focused episode covers the trainer's package search for a single host. Repeated evolution, crossover, cross-ascendancy discovery and accumulated archive learning require a campaign.

## Browser spot check

The level 95 one-button Smith of Kitava Shield Wall import started without a partner. Quick Full Overhaul allowed a partner. With seed 42, 15 iterations and the same engine bundle, the current and hybrid searches both chose Earthquake. The engine score rose from 36.5 to 40.9. The winner had 111,421 DPS and 81,688 EHP. Elapsed times were 362.0 and 504.3 seconds respectively. Concurrent workloads varied.

The package probe matched the standalone worker at 494,753 DPS and 38.13 fitness. Repricing its exported Sunder rotation yielded 488,416 DPS. The 1.3% difference needs investigation. The optimizer rejected it because 29,249 EHP falls below the relaxed 78% minimum on 62,350 starting EHP. The native example also had a large EHP loss on the trainer candidate (21,742 against 45,179). Compare combat outcomes and defense constraints before drawing conclusions from peak damage.
