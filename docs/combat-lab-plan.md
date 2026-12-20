# Combat Lab simulation plan

Proposed against v2.5.0 (ce0c8692). This is a practice simulation. Keep analytical build rankings, training campaigns and published scores unchanged. The first question to answer is whether two pilots can reproduce the same encounter from identical inputs and see why a hit missed.

## 1. Prove what the data can describe

Run a local export using the pinned Preview revision and a known archive. Record engine, game data and PoB revisions. Audit every variant for main and partner identity, attack rate, geometry, resources, pack selection, defensive stats and fallbacks. Treat missing, zero and unknown separately. Verify balanced index summaries against full exports. Include a legacy archive and an imported build. Compare active gem coverage with catalogue geometry. Report counts by archetype and missing field.

Use lifecycle_curve.py and site_exporter.py as the adapter boundary. Preserve metres, seconds, degrees and already scaled radii. Apply base geometry scaling once only for a compatible custom build. Record origin per field (witnessed, derived, assumed or unavailable). Distinguish an explicit stationary skill from a missing movement witness.

Resolve these before offering scored practice.

- Carry the selected pack mode, skill ID and rotation from sim.py alongside packDps. The value can fall back to configured or paid DPS. It cannot identify the winning skill or reveal the fraction of damage due to a secondary hit.
- Verify per-second resource units, on-hit conversions, unreserved pools, attack speed, cancellation rules and recovery gates. Do not spend a full second of mana on each attack. Require cost at commitment where known. Mark rate-based approximations.
- Export object lifetime, trigger eligibility, hit cooldown, break count, blast shape and overlap rules from verified interactions. Separate movement damage from terminal hits. When only aggregate DPS is known, allocate a single documented budget across the sequence. Never multiply aggregate damage by visual impacts, projectiles or ticks. Mark unresolved splits as illustrative.
- Version the scenario, snapshot, rules and event format. Gate support per mechanic. Geometry alone enables a range demonstration. Quantitative comparisons require validated damage, timing, sustain and incoming pressure.

## 2. A single executable timeline

Prototype a portable deterministic step function in the engine, shared by headless evaluation and interactive practice. Benchmark a compiled WASM core against a small reference fixture before committing to a runtime. Keep Python responsible for extraction, policy experiments and reference assertions. Avoid maintaining a second gameplay loop. Use a fixed 60 Hz simulation, swept collisions for fast paths, stable IDs, deterministic event ordering and separate random streams for encounters, policy and combat. Render independently.

Inputs are a versioned snapshot, encounter, seed and tick-stamped commands (move, aim, use skill, dodge, flask, wait). Validate locks, costs and cooldowns for every controller. Resolve movement, committed releases, collisions, object triggers, damage, recovery and deaths in a documented order. Emit positions, cast phases, shapes, resource deltas, rejected actions and causally linked hits. Save command logs and periodic state hashes for replay, seek and branching. Changing pilot starts a new attempt at the selected checkpoint.

## 3. Prove one encounter, then generalise

Start with a stationary range dummy, a fixed spread of moving targets and one scripted boss with a telegraphed slam. Keep health and pressure fixed across compared builds. Use a separate, clearly labelled normalized drill for weak or overpowered builds. Check the following cases with known snapshots. Numeric examples describe fixtures, not constants.

| Fixture | What must be visible and testable |
| --- | --- |
| Comet | Lock the target point, backflip 3 m, then land after 0.55 s. A moving target can escape the 2.8 m footprint. |
| Lightning Arrow | Travel at 49.7 m/s, test first contact and range, and respect firing movement. |
| Sunder and Stampede | Resolve ordered fissures and capped secondary events separately from charge travel, footsteps and terminal slam. |
| Explosive Grenade | Track airborne path, two bounces, fuse and cooldown independently. |
| Shield Wall plus a supported partner | Delayed segments, legal hits, destruction, expiry and blast overlap against a 0.70 m boss fixture. No duplicate explosion. |

Extend by delivery family through strike, slam, leap, blink, channel, nova, persistent hazard, totem, minion and utility. Require a trace, boundary tests and a clear unsupported state for each family. Track modifier coverage independently of family coverage.

## 4. Train and evaluate the pilot

Begin with an inspectable policy. Sample reachable positions, attack windows, partner setup, retreat and roll. Score expected hits, time exposed to visible threats, lost attack time and remaining resources over a short horizon. Use identical observation limits, movement locks and reaction presets for all benchmark pilots. No access to future random rolls. Explain each choice using the dominant reason and alternative cost.

Offer cautious, balanced and aggressive weights. Tune offline on varied seeds and layouts against a simple stand-and-fire baseline. Hold out boss patterns, layouts and builds. Report survival, completion, median time among completions, damage taken, effective uptime, missed areas, resource stalls and wasted dodges. Show failure counts with timings. Promote policy changes only after held-out evaluation. Keep player inputs local and separate from build training.

## Acceptance

Replay a command log across headless and browser runtimes and compare event order and state hashes, including pause, seek and frame stalls. Assert hit boundaries, target death, interruption, leech caps, shield delay, empty mana, simultaneous object hits and partner-only clear. Compare stationary sustained output against the source witness under matching conditions and document discrepancies before grading. Run the repository test suite with 12 workstealing workers and rerun failures serially. No production publishing.
