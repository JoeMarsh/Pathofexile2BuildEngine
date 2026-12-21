# Isolated overnight refresh

Use a fresh destination after any change to the scoring model or benchmark inputs. A prepared directory contains local Preview and game data. Keep it private, outside Git, releases and published files. The engine is copied from the working directory including uncommitted changes. The manifest records the parent commit, the Preview revision, a fingerprint of the copied inputs and the source archive checksums.

From the engine checkout with the project virtual environment active and a clean tracked Preview checkout, supply the directory containing the previous three standard lane snapshots. The one-button source is the local softcore one-button archive. If necessary, pass a validated offline Standard economy snapshot using `--economy`. A zero price count means floor and fallback pricing only.

```powershell
python scripts/prepare_refresh.py --dest build/tonight --previous $PreviousHourDirectory
python build/tonight/scripts/run_refresh.py --check
python build/tonight/scripts/run_refresh.py --smoke
```

Preparation requires a fresh directory, a stable game index and verified source queues. Check validates the frozen files and interpreter. Smoke launches 20 Low-priority Preview processes and compares Comet calculations. Both leave the archives untouched. Smoke requires 25 GiB free because it starts everyone together.

For rolling one-hour blocks run `python build/tonight/scripts/run_refresh.py --start --until-stopped`. The persisted end time is null. Each hour drains the workers, snapshots each available archive and copies its cumulative discovery logs before restarting lanes on those same archives. Analyse just the latest complete checkpoint to avoid double counting. Monitor snapshot errors for lanes without results. The STOP marker and resume procedure below also apply to rolling runs. Resume preserves the rolling schedule automatically.

For a fixed eight hours with warm workers use the following command.

```powershell
python build/tonight/scripts/run_refresh.py --start
```

The eight-hour clock starts with this command. No website export or publication runs. The supervisor launches up to 8 endgame softcore workers, 6 hardcore, 4 endgame SSF and 2 softcore one-button workers, in that order. Before each staggered launch it reserves 6 GiB and budgets 2 GiB per new worker. A lane can start smaller or wait if memory is tight. Reduced lanes get another chance to fill their allocation at hourly boundaries during hybrid discovery. Fully staffed lanes stay warm. Under 4 GiB free the trainer requests cancellation. Preview calculations already in progress may take time to drain. The supervisor allows three retries per lane after process errors.

The first hour starts fresh trainer episodes from structural hints in historical fitness order. Existing scores, learned scheduler state and previous verification decisions are excluded. The candidate logs record which old winners were attempted. The queue may exceed the time budget. Hybrid discovery starts when a lane's replay slice finishes and continues until the campaign deadline. Hourly checkpoints copy each saved archive without restarting workers or discarding in-flight work. The snapshot time and checksum are in each checkpoint's snapshot.json. See the supervisor console for snapshot failures and each lane's progress.log for episode counts.

To stop gracefully create an empty file named `STOP` in the prepared directory. Wait for the supervisor to exit. To continue, remove that marker and run the same frozen script with `--resume` before the original deadline. Resume preserves the original schedule, checks the campaign fingerprint and acquires writer locks. It cannot retroactively reconstruct missed checkpoints. Prepare a new directory for further work after expiry.

Before publishing, review per-lane counts, verify the final checkpoint hashes, rerun finalists against current benchmarks and rebuild exports from the selected archives. The prior site remains available during training.
