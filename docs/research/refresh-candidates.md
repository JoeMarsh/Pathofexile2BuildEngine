# Refreshing historical winners

The refresh lane uses a new archive. The old checkpoint is read only during preparation. Each historically verified archetype with no reported violations contributes a candidate. Past fitness determines dispatch priority only. The queue retains class, ascendancy, skill, budget and mode alongside structural parent hints such as supports, unique equipment and passive nodes. Old scores, votes, witnessed configuration, mechanic claims and planner feedback stay behind.

The worker starts a fresh seeded trainer episode around each parent. Equipment, links, partners and passives can change during that episode. The new result is not an exact replay of the previous loadout. The simulator scores it with the current mechanics and normal promotion rules. The queue itself cannot grant ranking credit. Archive admission requires a matching lane, matching build identity, a matching simulation version, finite fitness, affirmative verification and no hard violations. The verified archive gives the hybrid refinement lane new starting points. Independent evolution keeps its own parents.

Only the first hour is budgeted for this process. Workers stop accepting new candidates 90 seconds before its deadline and finish outstanding episodes. Rejected or failed candidates are logged. Untried candidates are left unranked. No provisional old scores fill gaps. The original snapshots remain available if another pass is wanted.

## Checks and resume

- Each lane has candidates.jsonl and a diagnostic candidates.results.jsonl. The authoritative replay cursor is discovery_state.refresh in its archive. Its queue digest, simulation version and iteration budget must match on resume.
- Each completed attempt writes an atomic archive checkpoint. A cancelled process can repeat an incomplete attempt. Experience and results logs are diagnostic and can diverge from the cursor on abrupt shutdown.
- Once hybrid training starts, resume that training through the prepared runner. Do not mix the replay queue into any other archive.
- Run the three focused controls with python -m pytest -n 0 tests/test_refresh_candidates.py.

## Local verification

In a separate single-worker dry run, the 481-entry standard softcore queue from the eighth 2.5.4 checkpoint supplied its highest-ranked candidate, Deadeye Rapid Shot. With 40 tree iterations the worker returned verified fitness 80.45, down from 83.43. The fresh archive had one episode and one archetype. Its experience record identified simulator v3.6. The change includes both a newly trained loadout and new simulation rules. It does not isolate a particular mechanic.
