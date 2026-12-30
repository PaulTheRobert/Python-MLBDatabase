# Historical backfill

The second migration adds raw.BackfillJob, raw.BackfillGame and raw.BackfillProgress.
No existing tables are dropped or rebuilt. The first migration stays unchanged.

## Workflow

1. **Plan** an immutable named job for a date range and one explicit game type
   (default R). Scope is limited to 367 days; schedule discovery uses 14-day
   queries and checks totalGames when provided. Every selected game is recorded,
   including non-final/excluded games. Each gamePk is queued once per job.
   When two distinct final schedule entries refer to the same gamePk, discovery
   fetches that game's current feed header, checks gamePk, game type, finality
   and official date, and prefers the matching observed schedule bucket (or
   the earliest observed bucket if the official date is absent). A warning
   lists the conflicting observations; no distinct gamePk is dropped.
   Identical duplicate entries need no fetch. An invalid or unavailable
   authoritative feed aborts planning; retry after resolving the error.
   The canonical game loader independently records the official date, and
   fully validates game content when it ingests it. The reconciliation fetch
   is not itself a canonical archive or load. Schedule warnings are not
   persisted as separate observations in the SQL ledger.
   The entire discovery snapshot is persisted
   in one transaction. Running plan again with the same name and scope returns
   current progress rather than refreshing the plan.
2. **Run** a batch of eligible pending games (100 by default). A game already
   in the warehouse is skipped only if its latest source hash exists in the raw
   archive, verifies on disk and matches a recorded successful load's counts.
   A newly loaded game is checkpointed only after its warehouse transaction
   returns successfully. Two workers cannot run the same named job at once.
3. **Inspect** counts with backfill-status or raw.BackfillProgress.
   Failure details are stored per game (ODBC errors sanitized).
4. **Retry** pending work by running again; use --retry-failed to include failed
   jobs after addressing the cause. Use `--failed-only` instead to run only failed
   checkpoints, without processing the pending queue. A Ctrl+C interruption does not mark the
   active game successful or failed; it remains eligible for the next run.
   If the game committed but the process stopped before checkpointing, the next
   execution recognizes and verifies the already loaded game.
5. **Reconcile** against official game results and independent datasets before
   treating the season as complete. A fully processed queue is not proof every
   expected game was present in the schedule snapshot or that the source is correct.

```sql
SELECT * FROM raw.BackfillProgress ORDER BY start_date, job_name;
SELECT * FROM raw.BackfillGame
WHERE status IN ('failed','excluded')
ORDER BY job_name,schedule_date,game_pk;
SELECT season, game_type, COUNT_BIG(*) AS games
FROM baseball.Game GROUP BY season,game_type ORDER BY season,game_type;
```

## Intentional limits

- Only supported final-status games of the requested game type qualify.
  Non-final/postponed/cancelled games remain visible in the ledger as excluded.
  A new job with a new name is required to discover later schedule changes.
- A backfill job is a schedule snapshot, not the current season scheduler.
  Completed queue entries are not automatically refreshed. To deliberately
  refetch pending games already loaded from a previous job, use
  --refresh-existing; use ingest-game for a targeted correction. Creating a new
  job allows revisiting previous dates.
- No direct changes to the canonical schema or to the first applied migration.
- Scope covers game, play, pitch and raw provenance only. Boxscore dimensions,
  player-game facts and independent reconciliation are separate milestones.
- Run the opt-in SQL integration tests in a disposable *_test database, not
  the real warehouse. Offline tests exercise interruption, retry, skip,
  integrity and schedule handling; live SQL Server/MLB verification is required
  before large historical backfills.
- No unattended parallel fetching yet; bounded sequential batches minimize API
  bursts and permit stopping at any time.
