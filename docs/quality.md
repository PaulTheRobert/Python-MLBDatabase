# Backfill quality audit

Once a job has been planned, the audit can run after any stopped batch. It
uses the persisted discovery scope, reads the SQL Server warehouse without
writing anything, and checks the same archive root used by ingestion.
No API request or database migration is required.

```powershell
.\.venv\Scripts\python.exe -m mlb_engine backfill-status --job season-2026 --failures
.\.venv\Scripts\python.exe -m mlb_engine audit-backfill --job season-2026
```

Run the audit **with ingestion and materialization stopped**. To get a
consistent database result, the SQL read transaction uses serializable isolation;
the transaction ends before the archive checks. Avoid simultaneous loading,
corrections, or archive maintenance. A complete season can take longer to
inspect than the initial small batch.

## How to interpret the report

- **queue_reconciled (exit 0):** the nonempty eligible queue is processed, every
  eligible game has current game and boxscore facts, and the checks identified no
  integrity errors. This does not prove completeness independent of the
  discovery snapshot or that an external source agrees.
- **incomplete (exit 2):** pending work, missing current boxscores, or no eligible
  games. Finish pending batches and boxscore materialization; then run again.
- **error (exit 1):** at least one failed checkpoint or integrity problem. Review
  the issue codes and sample game IDs. Repair/restore data or retry failed games
  deliberately; the audit never modifies data.

Excluded schedule entries are warnings with counts and example IDs; review them
to confirm their legitimate exclusion before calling a season complete.
A current corrected source revision can differ from the hash recorded in an
earlier successful backfill checkpoint. This is counted separately, not
treated as corruption, provided that both checkpoint and current loads can be
reconciled and current boxscore facts exist.

For each eligible game, the audit checks successful checkpoint provenance,
current stored play/pitch counts versus a successful current-revision load,
the canonical game's type, current archive path containment and file size,
current boxscore revision's declared counts versus actual child rows, and
official team scores versus the game score. `--verify-hashes` additionally
checks the SHA-256 digest of each current archive file; use it before final
season certification. Default mode checks only path, file existence and size.
Issue samples are capped per issue (default 20, max 100) but issue counts
include every affected game. A game can have multiple issues.

Pitch coverage reports non-NULL counts and missing counts for each selected
field (plus present fraction, when there are pitches). These rates are over
all source pitch rows, not an expectation that every pitch has a measured
value. In particular launch measurements are normally available only on some
batted balls. Do not interpret these missingness rates as evidence of errors
or impute them as zero.

## Full season routine

Run bounded batches, checking failures each time, then materialize boxscores.
Repeat these commands until the job's pending and failed counts are zero and
the audit reports no missing current boxscores.

```powershell
.\.venv\Scripts\python.exe -m mlb_engine run-backfill --job season-2026 --limit 250
.\.venv\Scripts\python.exe -m mlb_engine materialize-boxscores --season 2026 --limit 250
.\.venv\Scripts\python.exe -m mlb_engine audit-backfill --job season-2026 --verify-hashes
```

## Limits and follow-up

The audit compares warehouse facts against its own load ledger, raw file
manifest, and official boxscores. It does not yet compare a separate reference
dataset or all individual database values against their archived bytes. It
does not assert pitch-event counts equal official pitches thrown, or source
play counts equal official plate appearances; those grains differ.
Independent schedule and result verification, field-level data audits,
historical feature availability, and holdout readiness remain separate tasks.
