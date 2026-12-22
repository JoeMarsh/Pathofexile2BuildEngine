# Isolated overnight refresh

Use a fresh destination after any change to the scoring model or benchmark inputs. A prepared directory contains local Preview and game data. Keep it private, outside Git, releases and published files. The engine is copied from the working directory including uncommitted changes. The manifest records the parent commit, the Preview revision, a fingerprint of the copied inputs and the source archive checksums.

Every lane is a pinned run (see "Pinned runs, qualification and qualified files" in the [mechanics audit](mechanics-audit.md)). It lives in `lanes/<name>/run`, with its own manifest, archive in `cache/`, saved discoveries, feedback, logs and candidate stream. Pass `--steam-dir` with the installed client's folder so the lanes run in production mode and record the client build. Without it they are labelled analysis and nothing they produce can be called qualified. Preparation refuses an engine that has no pinned run support, so an old revision cannot start a new campaign.

From the engine checkout with the project virtual environment active and a clean tracked Preview checkout, supply the directory containing the previous three standard lane snapshots. A snapshot of the one-button lane in that directory is used too. Without one the local one-button archive is.

Pass a price snapshot with `--economy`. Preparation refuses one with fewer than 200 prices, because every item without a price is charged a flat guess and cheap builds can then hardly use uniques. Permanent Standard has almost no listings early in a patch, so use the current league's snapshot. It is stored under the name the engine looks up. `price_source`, `price_time` and `price_count` in `campaign.json` say where the numbers came from. `--allow-unpriced` accepts a small snapshot anyway.

```powershell
python scripts/prepare_refresh.py --dest build/tonight --previous $PreviousHourDirectory --economy $LeaguePrices --steam-dir $GameDirectory
python build/tonight/scripts/run_refresh.py --check
python build/tonight/scripts/run_refresh.py --smoke
```

Preparation requires a fresh directory, a stable game index and verified source queues. The index is `build/game-index/game.sqlite` in the engine checkout. A linked worktree without its own copy uses the one named by `POE2_GAME_INDEX_DB`. Check validates the frozen files and interpreter. Smoke launches 20 Low-priority Preview processes and compares Comet calculations. Both leave the archives untouched. Smoke requires 25 GiB free because it starts everyone together.

For rolling one-hour blocks run `python build/tonight/scripts/run_refresh.py --start --until-stopped`. The persisted end time is null. Each hour the lanes stop starting new tries 150 seconds before the end, finish the running ones, snapshot each available archive and copy its cumulative discovery logs before restarting on those same archives. Analyse just the latest complete checkpoint to avoid double counting. Monitor snapshot errors for lanes without results. The STOP marker and resume procedure below also apply to rolling runs. Resume preserves the rolling schedule automatically.

For a fixed eight hours with warm workers use the following command.

```powershell
python build/tonight/scripts/run_refresh.py --start
```

The eight-hour clock starts with this command. No website export or publication runs. The supervisor launches 6 endgame softcore workers, 6 hardcore, 2 SSF, 2 one-button, 2 mid and 2 league start workers, in that order. The two cheap lanes look for builds that are good on low gear, which working backwards from an expensive build would miss. Free memory means free RAM, or what Windows can still promise to programs if that is less. Before each launch the supervisor reserves 7 GiB and budgets 1.25 GiB per new worker, including lanes that started within the last minute. A lane can start with two workers or wait if memory is tight. The lane with the least worker time for its share goes first. The first lane finishes its running tries and starts none under 5 GiB free, and drops them under 3 GiB. Each later lane gives way 0.75 GiB sooner, so a squeeze by another program ends one lane at a time. After a lane gave way nothing starts for 3 minutes, and only as many workers run as were left, at least 4. Every 5 calm minutes allow 4 more, up to all 20. A build job that takes and frees 40 GiB every few minutes would otherwise end every try before it finishes, because one takes up to two minutes. Once every lane runs and there is memory to spare, the lane that lacks the most workers ends its tries and starts again with more. `supervisor.log` records the two cases as `yielded` and `regrow`.

A lane that fails is started again up to three times an hour. After that it rests while the others continue. If a worker process crashes during the replay, the pool is rebuilt and the unfinished builds run again. A build that crashes twice is skipped and counted in the log.

The first hour starts fresh trainer episodes from structural hints in historical fitness order. Existing scores, learned scheduler state and previous verification decisions are excluded. The candidate logs record which old winners were attempted. Each lane replays 30 builds per worker, over several sessions if needed, then switches to hybrid discovery for the rest of the campaign. Discovery can still pick any old build that was not replayed as a starting point. Its time is split 35% evolution, 30% tuning, 20% refinement, 10% coverage and 5% packages. The six lanes share short hints about which class and skill pairs did well (`arm_hints`). A hint only changes what a lane tries next. It never carries a score over. Hourly checkpoints copy each saved archive without restarting workers or discarding in-flight work. The snapshot time and checksum are in each checkpoint's snapshot.json. See the supervisor console for snapshot failures and each lane's progress.log for episode counts.

Tuning edits the exact saved loadout of a strong build instead of generating a new one: one passive swap, anoint, mod on a rare ring, amulet or jewel, or support at a time. Each edit is judged by its simulated score, helpful ones are stacked, and the result is kept only if the complete verification and scoring path agrees. Checked on fights the search never used, 19 of 20 strong builds gained, 1.5 points on average in 100 seconds. Refinement of builds that strong gained a third of that or less per worker hour. A build stops being tuned after two tries without a gain. When refinement finds a build above the score that the tuned one had before tuning, it gets its own tuning before the two are compared, so a tuned build does not block better ideas.

To find out whether the discovery search earns its keep, prepare two campaigns from the same rescored archives, one with `--policy hybrid` and one with `--policy evolution`, which is plain training. Run both at the same time with equal workers and compare the best score per skill and the number of builds above 60 after equal worker hours. A part of the search that does not beat plain training should be removed.

To move a running campaign to a newer engine, stop it after a checkpoint and rescore that checkpoint. `collect`, `reprice_archives.py` and `merge` rescore every build from its exact saved loadout. Rescore with the catalogues and prices of the new campaign, which are those in the old campaign's `data/cache` unless you change them. Pass the merged folder as `--repriced`, and the old campaign's `--previous` again if its builds should stay available as parents and hints. Set `POE2_POB_ROOT` to the old campaign's `preview` folder for the rescoring, because a live Preview checkout can hold untracked files that a campaign copy does not. Do not edit the engine between rescoring and preparation. Preparation compares the two and refuses a difference. To keep working meanwhile, copy the tracked and new files, `data/cache` and the `.git` file to a separate folder, and rescore and prepare from there. The old campaign can train on until the new one is ready.

```powershell
python scripts/reprice_cohort.py collect --cache $CheckpointArchives --out build/move/cohort
python scripts/reprice_archives.py --input build/move/cohort/entries.jsonl --out build/move/replay --cache-dir $OldCampaign/data/cache --workers 16 --seed 50000 --boss-runs 1200 --map-runs 840
python scripts/reprice_cohort.py merge --cohort build/move/cohort --results build/move/replay/results.jsonl --out build/move/archives
python scripts/prepare_refresh.py --dest build/next --repriced build/move/archives --previous $OldCheckpoint --economy $LeaguePrices --steam-dir $GameDirectory
```

Start a long campaign outside the shell of an agent or an editor. Such a shell can end all its child processes when it closes. On Windows `Invoke-CimMethod Win32_Process Create` starts an independent process.

To stop gracefully create an empty file named `STOP` in the prepared directory. Wait for the supervisor to exit. To continue, remove that marker and run the same frozen script with `--resume` before the original deadline. Resume preserves the original schedule, checks the campaign fingerprint and acquires writer locks. Each lane compares the engine, registry, Preview, client, catalogues and prices with its manifest before it continues, and refuses when any of them changed. A game update during a campaign therefore ends it. Keep its results and prepare a new directory. A lane archive is never continued under another manifest. It cannot retroactively reconstruct missed checkpoints. Prepare a new directory for further work after expiry.

Before publishing, review per-lane counts, verify the final checkpoint hashes, rerun finalists against current benchmarks and rebuild exports from the selected archives. The prior site remains available during training.
