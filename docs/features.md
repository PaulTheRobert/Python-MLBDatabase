# Historical team features: team_history_v1

The first model dataset is a **retrospective reconstruction**, not proof of what
was published or knowable before a historical game. Only current, audited
final game and boxscore facts are used. Official corrections may have arrived
after the historical cutoff; pregame lineup, pitcher and odds snapshots are
not part of this export. Do not claim a market edge based on this dataset.

## Smoke test

Pause backfill and boxscore materialization first. From the repository root:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine export-team-features --job season-2026 --output-dir data/features/2026-smoke --allow-incomplete
```

A partial export is deliberately marked smoke_test_only. It must not be used
to assess a model, even if some teams have enough games. It includes only
loaded, current-boxscore games and may omit games that should be in rolling
history. Any detected integrity errors block exports even in smoke mode.

For a complete, calendar-year regular-season job, pause ingestion, reconcile
all eligible games and materialize their current boxscores. Run the export
without `--allow-incomplete`. The export automatically performs the full
current archive hash audit and refuses an incomplete job. Review excluded
schedule entries and perform independent completeness verification separately.
Choose a fresh output directory for each export; the exporter never overwrites
a previous dataset. Data and artifacts are ignored by Git.

## Grain and features

One row per eligible, currently materialized regular-season game with a usable
target cutoff and binary result. The label `home_win` is separate; game IDs,
team IDs, dates, cutoffs, and labels are not numeric predictive features in
this version. The manifest explicitly lists the predictor columns.

Each side gets:
- Season-to-date prior game count and prior win percentage.
- Last 5, 10, and 20 available-game sample counts and win percentages.
- For each window, runs scored, runs allowed, hits, home runs, walks, and
  strikeouts per game.

Counts reveal short windows at the beginning of the season. A zero-history
team gets count 0 and NULL rates. If any member of a window is missing a
statistic, its rate is NULL rather than assuming zero or quietly changing
the denominator. Preserve these NULLs for a later training pipeline. Tied
games do not contribute to history or labels in the binary model.

## Availability contract

For a target, the retrospective cutoff is the earlier of the canonical
scheduled start and the first indexed play's recorded start. If either
timestamp is absent, omit the target. Source games are allowed into rolling
history only if their official date is strictly earlier than the target
official date, they belong to the same season, and their reconstruction
availability proxy is strictly before the target cutoff. The proxy is
maximum recorded play end time plus 60 minutes, requiring a complete terminal
play with a valid end timestamp and a known first-play start. This prevents
a suspended game's later outcome from entering features before its recorded
completion. Missing timestamps or tied outcomes exclude games from history.
Same-official-date results are never included, even in doubleheaders, so this
model intentionally lags some information. The history window is sorted by
availability time, with official date and gamePk as deterministic tie breakers.
History resets each season, without last-season priors in this first version.

These are deliberately conservative temporal proxies. The source timestamps
are taken from the final historical feed and are not immutable pregame
publication records. They cannot prove that all boxscore facts or final
corrections were visible at the cutoff. Genuine point-in-time prospective
lineup/odds/stat snapshots remain separate work.

## Artifacts

- team_features.csv: identifiers, binary label, feature columns (empty cells
  for NULL rates).
- source_revisions.csv: each input game ID, source hash, reconstructed cutoff
  and availability timestamps, and target/history inclusion flags.
- manifest.json: spec version, scope, audit status, input/output counts,
  feature dictionary, assumptions and artifact SHA-256 hashes.

The records are extracted in a serializable SQL read transaction after the
quality audit. Do not run with concurrent loading, corrections or file
maintenance; those two reads are not a single global snapshot. No database
tables are written or altered. Later model training should hold the final
historical evaluation period out until model and rules are frozen, and use
chronological rather than shuffled splits.
