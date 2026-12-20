# PoB2 training performance

These measurements start with the engine after [the simulation speed work](sim-throughput.md), including the MAIN-only item and support probes. They measure changes to the headless bridge and the trainer. The installed PoB2 source is unchanged.

## State boundaries

1. Full specs still create a fresh build. Before equipment is installed, calculate MAIN to unlock conditional slots and reconcile weapon sets. Keep the normal frame so PoB clears global state, builds complete outputs and updates its controls. An unchanged or missing revision or a dirty build still triggers an explicit calculation afterwards. Keep minion and warcry selection.
2. Non-export tree and skill probes calculate MAIN, including Full DPS. Discard the previous incremental calculator and construct the next one on first use, with the original preview-tree setting. Always use the normal path for exports and when the necessary PoB methods are unavailable. Review the MAIN sequence and the indexed GetMiscCalculator contract when changing Preview.
3. An immediately repeated unique item trial may reprice the loaded character only when the build is the same and only known combat conditions change. The empty skill patch preserves existing groups. Recompute PoB stats and witnesses. Force full loading on structural edits, other configuration changes, disabled slots, permanent minion count solves, intervening gear or witness probes, exports and failed repricing. No results persist between builds.

Keeping the normal frame is deliberate. Skipping it in a prototype also bypassed display and input state updates. We did not adopt that shortcut.

## Controls

Run the following with the engine environment and the same Preview checkout for both revisions.

```powershell
$env:PYTHONPATH = "$PWD/src;$PWD/scripts"
$env:POE2_WORKER_PRIORITY = "low"
$env:PYTHONHASHSEED = "0"
python -m pytest -n 0 tests/test_full_spec_output.py tests/test_patch_output.py tests/test_unique_reprice.py tests/test_candidate_output.py
python scripts/benchmark_packages.py --root build/pob-trial/sunder --policy packages --seed 42 --skills Sunder --ascendancy "Smith of Kitava" --iterations 40 --episodes 1 --workers 1 --timings
```

Repeat with distinct empty output directories for Shield Wall on Smith of Kitava and Comet on Stormweaver. Keep both game inputs and the Preview revision fixed. Compare manifest fields except source digests. Compare each entry excluding only updated_at, elapsed and process_cpu. Use the same instrumentation on both sides. Timed runs here also logged raw bridge traffic locally to compare intermediate answers. Keep those logs private.

## Isolated measurements

- Across 108 full Sunder calls, process CPU fell from 53.73 to 44.23 seconds. Stats, group witnesses and XML matched. The PoE2 build JSON inventory matched after sorting slots.
- In a separate replay of 513 calls, 123 tree and 262 skill probe results matched. Combined incremental CPU fell from 26.51 to 16.51 seconds. The score batches and witnesses matched as well.
- Eighteen eligible gear repricings matched complete Preview results with 9.16 versus 1.69 CPU seconds.

These are isolated experiments. The savings overlap because repricing replaces a full evaluation with an incremental call. Use complete episodes for the total effect.

## Complete episodes on Preview bc8bf09e0

Python 3.12.13, single worker, seed 42, 40 iterations each. The baseline already included the faster simulator and transient item and support probes. Baseline ran Sunder, Shield Wall then Comet. The optimized engine ran the reverse order. Only the engine digest changed across paired manifests.

| Main skill | Full spec calls | Before | After | Time saved | Fitness on both |
|---|---:|---:|---:|---:|---:|
| Sunder | 108 → 90 | 121.33 s | 80.89 s | 33.3% | 40.11 |
| Shield Wall with Sunder | 163 → 163 | 150.23 s | 98.83 s | 34.2% | 50.62 |
| Comet | 88 → 88 | 119.58 s | 98.61 s | 17.5% | 48.95 |
| Total | 359 → 341 | 391.14 s | 278.33 s | 28.8% | |

CPU cost fell from 382.61 to 279.33 seconds (27.0%). This workload completed 40.5% more episodes per unit time. Three fixed single-worker examples do not establish throughput across all skills or under 20-worker contention. Some baseline measurements overlapped development probes. No active campaign or published build was changed.

Every saved trial field matched except timestamps and timers. Across 1,970 paired calls, 18 full spec calls became skill/configuration probes. No candidate batches or iterations were removed. All 5,939 passive, 2,556 support, 855 item and 174 modifier rows matched. Compare decoded results excluding elapsedMs, normalizing order only for inventory and equipped slots, radius node sets and FullDPSSkill XML rows.

Three Shield Wall responses differed on the unnamed gem in the On Kill Monster Explosion group. Four fresh workers running the original bridge with the same initial input reported ownDPS of 0, 0, 4,350 and 4,350. This independent variation remains unresolved. It did not affect candidate scores or the selected entry here. Do not treat either value as verified.
