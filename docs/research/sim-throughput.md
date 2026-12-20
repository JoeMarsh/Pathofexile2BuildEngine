# Encounter and training throughput

## Measuring the same work

Use the same Python, game data, Preview commit and machine for both revisions. Use an empty output directory on each run. Avoid setting a wall clock deadline. An episode stopped by time may visit different candidates. This benchmark does not publish or modify an active campaign.

```powershell
$env:PYTHONPATH = "$PWD/src;$PWD/scripts"
$env:PYTHONHASHSEED = "0"
$env:POE2_WORKER_PRIORITY = "low"
python scripts/benchmark_packages.py --root build/throughput/trial-01 --timings --workers 1 --policy packages --seed 42 --skills Sunder --ascendancy "Smith of Kitava" --iterations 40 --episodes 1
```

Compare the manifest inputs and Preview revision, then compare every field in the trial rows except updated_at, elapsed and process_cpu. Timings are inclusive. Map bosses contribute to both simulate_boss_encounter and simulate_map_suite, which both contribute to simulate_build_suite. Never sum these three entries. Lua timings include the Python bridge and decoding. The per-call process timer on Windows has limited resolution, so use process_cpu from the trial row for overall CPU comparisons.

## Simulation

Compare against the pre-optimization v3.6 implementation with the same encounter model, fixed evaluations from the [Waystone benchmark](waystone-device.md) and identical standard recovery flask inputs. Warm up at seed 999 and alternate which implementation runs first at seeds 1000 through 1011. Use the same five Smith of Kitava setups at each budget. Time only simulate_build_suite. Serialize the complete dataclass tree and require exact equality, including per-scenario results. All 195 pairs matched, including the warm-ups.

| Maps / boss runs | Before median | After median | Time saved |
|---|---:|---:|---:|
| 6 / 10 | 11.44 ms | 7.68 ms | 33% |
| 24 / 24 | 38.05 ms | 22.12 ms | 42% |
| 80 / 80 | 130.99 ms | 70.93 ms | 46% |

Each row has 60 timed pairs. Absolute times depend on machine load. These are paired comparisons against v3.6. Comparing values measured at different times to v3.5 does not isolate the cost of the additional mechanics.

A separate alternating run paired the v3.5 simulator with optimized v3.6 on the same five inputs and seeds. Screening medians were 8.96 and 7.94 ms respectively. Finals were 69.69 and 68.87 ms, effectively back to parity. This is a speed comparison only. The encounter models intentionally differ between these versions.

- Share coverage, action costs, exposure and adjacent-pack intersection results only within a suite. Recalculate the chosen action for every map using its resistances, pack health, monster speed and range compression.
- Calibrate mitigation once per defence snapshot. Preserve the hit-specific armour curve. Move invariant recovery factors out of combat ticks. Keep the same tick duration, samples, hit rolls, map generation and movement decisions.
- For temporary item and support trials, evaluate Preview's MAIN output with weapon-set reconciliation. Retain the standard BuildOutput fallback when the corresponding hooks are unavailable. Rebuild the full output after restoring the build. Compare with a full-pass control in tests/test_candidate_output.py whenever Preview changes.
- An independent replay checked 381 support candidates and 261 item candidates. Scores and batch baselines matched. CPU time for those four batches fell from 30.83 to 16.39 seconds. The complete episode includes additional batches.

## Single-worker training

Two paired runs used Python 3.12.13 and Preview bc8bf09e0. Only the engine digest changed in the run manifests. The first pair used wall timers on the bridge and simulator. The second used the benchmark's timing switch on both versions and ran the optimized version first.

| Pair | Wall time before → after | Process CPU before → after |
|---|---:|---:|
| 1 | 155.33 → 151.38 s | 136.44 → 128.91 s |
| 2 | 116.97 → 117.92 s | 113.03 → 106.31 s |

Total CPU time fell by 5.7%. Total elapsed time fell by 1.1%, with one pair slightly slower. Background load varied. These two repeats of one archetype do not establish a campaign throughput improvement. Both pairs returned identical entries apart from timestamps and timers, including 492,913 effective DPS, 40.11 fitness and verified status. In pair two, support scoring used 16.88 → 8.34 CPU seconds and item scoring 14.25 → 10.59. Full spec evaluation remained the largest cost at 108 calls and roughly 49 CPU seconds.

An experimental branch also skipped a repeated full output pass during spec setup. Its smaller gain and the risk of stale weapon-set or export state did not justify including it. Keep the full build setup and final output passes.

## Limits

The live PoB group labelled On Kill Monster Explosion sometimes returned zero own DPS and sometimes 5,109 on the same input even with the original bridge, before any optimized probe. Its active gem name was empty. This is an unresolved reproducibility issue. The paired training outputs below are the check for effects on the selected entry. The unchanged simulator inputs independently isolate simulator accuracy from PoB variation.

In the first baseline, two simulation calls accounted for only 0.068 seconds of 155.33 seconds. For this workload a Rust simulator could save at most that time. Profile separately before making the same decision for mass replays or a workload that invokes combat for every candidate. For training, further investigation should start with full PoB spec evaluations and their required state transitions.
