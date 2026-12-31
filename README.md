# MLB Prediction Engine — 2027 revival

A reproducible MLB baseball forecasting research project targeting the 2027
regular season. The primary analytical warehouse is **local SQL Server
Developer Edition**. Python handles source ingestion and later modeling.

Start with a reliable baseball data warehouse, then add point-in-time features,
calibrated probability models, and prospective paper-market evaluation. No
sportsbook edge is claimed. See [tracking epic #2](https://github.com/PaulTheRobert/Python-MLBDatabase/issues/2).

## Status: v0.1 ingestion foundation

- MLB Stats API schedule discovery and final game feed fetch with bounded retries.
- Exact JSON archives and per-observation manifests stored outside Git.
- Validated game, source play and pitch records; missing tracking data stays NULL.
- Versioned SQL Server migrations, keyed tables, transaction per game, reconciliation.
- Offline fixture replay and date-range workflow; failures return a nonzero exit code.
- Persistent, resumable historical backfill queue.
- Official team, batter and pitcher boxscores and source-revision snapshots.
- Synthetic unit tests and opt-in SQL Server integration tests.

**Read before running:** Legacy scripts in `Python/`, `SQL/`, `Load_event.py`,
`pbi/` and `rdl/` remain as historical reference. Do not execute their DDL
against a database. This implementation uses a dedicated new database and
refuses system databases and the original `MLB` database name.
[Original README](docs/legacy-readme.md).

## Quick start (Windows / PowerShell)

Requirements: SQL Server Developer (local), SQL Server Management Studio or
another SQL client, Python 3.11 or 3.12, and Microsoft's ODBC Driver 17 or 18 for SQL Server.
Create a separate database using SSMS while connected to your local instance:

```sql
CREATE DATABASE [MLB2027];
GO
```

From the repository root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[sqlserver]"

$env:MLB_SQL_CONNECTION_STRING = "Driver={ODBC Driver 18 for SQL Server};Server=localhost;Database=MLB2027;Trusted_Connection=yes;Encrypt=yes;TrustServerCertificate=yes;"
$env:MLB_RAW_DIR = "data/raw"

.\.venv\Scripts\python.exe -m mlb_engine init-db
```

Use the exact installed ODBC driver name (Driver 17 is supported as well as Driver 18). Check the installed drivers with `python -c "import pyodbc; print(pyodbc.drivers())"`. If editable installation stalls, upgrade pip, setuptools and wheel, then retry with `--no-build-isolation`.

Replace `localhost` with your actual SQL Server instance name if needed
(for example, `localhost\DEV`). Windows integrated authentication is the
default example. `TrustServerCertificate=yes` is for a local development
instance using a self-signed certificate; do not use it to bypass verification
on a remote server. Never commit connection strings or credentials.

### First real game

Use the historical game ID from the original repo's example (631377).
The first command verifies source compatibility and persists the raw snapshot
without opening a database connection; the next two load and repeat the game.
The source game type is stored as supplied, not assumed to be regular season.

```powershell
.\.venv\Scripts\python.exe -m mlb_engine ingest-game 631377 --validate-only
.\.venv\Scripts\python.exe -m mlb_engine ingest-game 631377
.\.venv\Scripts\python.exe -m mlb_engine ingest-game 631377
```

Look for JSON status `validated`, then `inserted`, then `unchanged` (unless
MLB's feed bytes have changed, in which case a more recent observation can be
`replaced`). Run [the smoke-check queries](docs/smoke-test.sql) in SSMS.

For one completed regular-season date:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine ingest-range --start 2026-07-01 --end 2026-07-01
```

Use small date batches for backfill initially. Discovery filters by source game
type and supported final status; similar games or doubleheaders are kept
separate by the MLB gamePk. Game errors are reported and the range continues;
the final JSON summary lists failed IDs and the exit code is nonzero.
A rerun intentionally refetches the source and skips identical canonical
revisions. For multi-day and season-size operations, use the new persistent backfill queue.

### Resumable historical backfill

Apply the pending migration first: `python -m mlb_engine init-db`. Then plan a
small test range that includes the previously ingested date:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine plan-backfill --job trial-2026-july --start 2026-07-01 --end 2026-07-03
.\.venv\Scripts\python.exe -m mlb_engine run-backfill --job trial-2026-july --limit 10
.\.venv\Scripts\python.exe -m mlb_engine backfill-status --job trial-2026-july --failures
```

Re-run the second command until pending is zero. Previously successful
checkpoints are not fetched again; an already-loaded game is skipped only if
its current canonical data, prior load counts and raw archive hash match.
If any games fail, inspect the status and retry explicitly with
`run-backfill --job trial-2026-july --limit 10 --retry-failed`.
For season-size scope, use separate jobs per year with small batches (default
100 games, limit 2500); do not start a full backfill until the trial is verified.
See [backfill workflow and limitations](docs/backfill.md).

### Official game boxscores

Materialize the current revision of already loaded games from their local raw
archives, with no API requests. Apply the migration before the first run:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine init-db
.\.venv\Scripts\python.exe -m mlb_engine materialize-boxscores --season 2026 --limit 10
.\.venv\Scripts\python.exe -m mlb_engine boxscore-status
```

Review coverage and any failed game IDs. Repeat with a larger bounded limit
after the first successful run. See [boxscore workflow and schema](docs/boxscores.md).

### Backfill quality audit

Use the read-only audit after a batch has stopped to reconcile the job scope
against canonical facts, current boxscores, archive paths/sizes, and load
counts, and profile missing pitch measurements:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine audit-backfill --job season-2026
```

Add `--verify-hashes` for full current archive SHA-256 checking. See
[quality checks and exit codes](docs/quality.md); an internally reconciled
queue is not independent certification of season completeness.

### Retrospective team features

After pausing ingestion, generate an auditable local CSV smoke-test dataset:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine export-team-features --job season-2026 --output-dir data/features/2026-smoke --allow-incomplete
```

See [feature availability rules and artifact contract](docs/features.md).
The partial dataset is not appropriate for training or evaluating a model.
Full exports require a reconciled calendar-year job and archive digests.

### Offline probability baseline

Install the optional modeling extra in a separate environment or after pausing
ingestion. Run a synthetic training/validation exercise without SQL Server:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[sqlserver,model]" --no-build-isolation
.\.venv\Scripts\python.exe -m mlb_engine smoke-baseline --output-dir data/models/synthetic-smoke
```

[Baseline modeling and evaluation contract](docs/baseline.md). Synthetic
metrics are not evidence of MLB predictive skill. The development trainer
requires completed audited feature exports and reserves 2025 onward for
a later frozen evaluation.

### Daily Elo replay

Run a deterministic synthetic replay (no database, API or optional model dependency):

```powershell
.\.venv\Scripts\python.exe -m mlb_engine smoke-elo --output-dir data/models/elo-synthetic
```

A reconciled development-season export can later be used with `replay-elo`.
See the [daily replay contract](docs/elo.md). The reserved holdouts remain locked.

### Unified probability comparison

Use the optional model dependencies to run `smoke-evaluation` on synthetic
data, or `evaluate-models` on reconciled development-season exports created
with `export-team-features --daily-cutoff`. See the
[common cutoff and model comparison contract](docs/evaluation.md).

### Historical odds pilot

The explicit `fetch-historical-odds` command collects one paid historical
US-region MLB moneyline snapshot into a local archive. See the
[provider pilot and timestamp rules](docs/odds-pilot.md). No market quote
is joined to baseball games or used for evaluation yet.

Replay the synthetic fixture without accessing MLB or SQL Server:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine replay-game 999000099 tests/fixtures/final_game.synthetic.json --validate-only
```

A saved feed can initialize an empty game via replay, but a different replay
payload is not allowed to overwrite existing canonical facts. Refetch the
current API feed for official corrections.

## Tests

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The SQL integration suite is **opt-in**. Create a disposable database named
`MLB2027_test`, set the connection string to that database, and then:

```powershell
$env:MLB_RUN_SQL_INTEGRATION = "1"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
Remove-Item Env:MLB_RUN_SQL_INTEGRATION
```

The integration test refuses a database name not ending in `_test`. It creates
the schema and writes/deletes only dedicated synthetic game IDs, tests duplicate
loads, correction replacement, boxscore revision visibility and rollback on a constraint violation. Use
a dedicated disposable database even so.

## Data architecture

```text
MLB schedule / completed game feed
   -> data/raw/game/<game_pk>/<sha256>.json
   -> data/raw/observations/<game_pk>/<timestamp>-<sha256>.json
   -> normalized, score-reconciled records
   -> SQL Server raw.GameFeed + baseball.Game / Play / Pitch
   -> official boxscore facts + game-revision identity snapshots
   -> future point-in-time features, models and forecast ledger
```

[Warehouse grain and design notes](docs/warehouse.md).

The current canonical tables hold the most recent loaded final source revision,
not pregame information or historical knowledge as of game time. All archived
raw revisions and retrieval timestamps are deliberately separate. Historical
training features must later use explicit as-of cutoffs and cannot treat today's
retrieval of an old game as proof that every attribute was known pregame.

No legacy database migration, historical coverage, automated point-in-time
features, odds integration or model training has been completed yet.
