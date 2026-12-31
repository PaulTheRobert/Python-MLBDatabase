# Free-first historical moneyline ingestion

**Budget: $0.** This milestone has no network client, payment capability,
subscription, or automatic quota usage. The import command only reads files
on disk. It works independently of the modeling and paid-provider pilot branches.

## Data sources and rights

* [FastballAPI line movement](https://fastballapi.com/docs/get-line-movement)
  documents one game per request, individual sportsbook captures, paired
  American moneylines, and a 10-credit price per call. Its documented free
  tier has 500 credits/month with no card required; see the
  [free-plan details](https://fastballapi.com/docs). Use a free-only
  account and verify remaining credits/pricing before making any requests.
  No upgrade, purchased credits, or paid overage. History availability does
  not guarantee that every historical game has detailed snapshots.
  [Usage rights](https://fastballapi.com/docs/usage-rights) allow research
  and model training; do not redistribute raw odds or bulk data. Store
  provider responses only under ignored local `data/` paths.
* [SportsBookReview bulk JSON](https://github.com/ArnavSaraogi/mlb-odds-scraper)
  is linked from the scraper project's README. Its documented date-keyed
  file contains book-specific opening and current lines. No capture timestamp
  or confirmed closing semantics are documented. A public download is **not**
  a data-use license. Do not download/import the bulk file until the original
  data's research/storage permission has been checked. No scraper is bundled.

Each import requires `--confirm-data-rights`. That is a user confirmation,
not a licensing determination by the importer. Never commit actual odds,
vendor payloads, credentials or normalized licensed exports. Synthetic fixture
data is clearly marked and does not represent an MLB game.

## 1. Offline smoke test (zero credits, no SQL)

From the repository root, with your existing virtual environment:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine import-free-odds --provider fastballapi --file tests/fixtures/fastball.synthetic.json --confirm-data-rights --archive-dir data/odds/smoke
```

Expect one source event, two paired snapshot quotes, one rejection
(`capture_not_before_provider_start`), and `sql_disposition: not_loaded`.
Both `matched_to_mlb_games` and `eligible_for_point_in_time_evaluation`
are false. **Do not load the synthetic fixture into MLB2027.**

## 2. Obtain a real development-year FastballAPI sample

Create a free-only account at [FastballAPI](https://fastballapi.com/), verify
that there is no payment method or paid plan, review usage rights, and obtain
an API key. Do not share it in chat or put it into Git. The following is an
optional **single** manual request at the documented free-tier cost of 10
credits (subject to checking the current quota/terms). It uses the example
2024 provider game ID from the line movement documentation, not an MLB gamePk.
No retries or paid fallback. Actual historical coverage is unverified.

```powershell
New-Item -ItemType Directory -Force data/odds/inbox | Out-Null
$env:FASTBALLAPI_API_KEY = Read-Host "FastballAPI free account API key"
$sample = "data/odds/inbox/fastball-401569531.json"
if (Test-Path $sample) { throw "Sample already exists; do not overwrite or repeat the request" }
try {
    Invoke-WebRequest -Uri "https://mcp.fastballapi.com/v1/get_line_movement" `
        -Method Post -Headers @{"x-api-key" = $env:FASTBALLAPI_API_KEY} `
        -ContentType "application/json" -MaximumRedirection 0 -TimeoutSec 30 `
        -Body '{"game_id":"401569531","all_snapshots":true,"league":"mlb"}' `
        -OutFile $sample
} finally {
    Remove-Item Env:FASTBALLAPI_API_KEY -ErrorAction SilentlyContinue
}
```

If the request fails, returns no rows or credits are exhausted, stop and review
the account and response; do not upgrade, repeat automatically, or fabricate
an odds snapshot. If the provider returns a differently shaped response,
keep the original local file for schema debugging.

```powershell
.\.venv\Scripts\python.exe -m mlb_engine import-free-odds --provider fastballapi --file data/odds/inbox/fastball-401569531.json --confirm-data-rights
```

Share **only** the resulting aggregate report (not the actual odds file or key)
for validation. Local import is free and can be repeated as often as needed.

If permission is later confirmed for the bulk SBR file, save the downloaded
JSON in `data/odds/inbox/mlb_odds.json` and run:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine import-free-odds --provider sbr_bulk --file data/odds/inbox/mlb_odds.json --confirm-data-rights
```

This pilot is restricted to regular-season source events through 2024.
Rows from 2025+ are counted as exclusions, never normalized; outcome fields
are not extracted. Entire raw files are preserved for provenance, so do not
inspect reserved years' prices or outcomes to tune the model.

## 3. SQL Server staging (after offline validation)

The additive migration `004_market_staging.sql` creates:

| Table | Grain |
| --- | --- |
| market.SourceImport | One exact provider file, identified by SHA-256; parser spec, archive path, size, local import time and summary |
| market.SourceEvent | One source event per file ordinal; source ID if supplied, original home/away names, reported date and start |
| market.SourceMoneyline | One paired home/away American price observation per source event, bookmaker, quote kind and capture time (if supplied) |

Pause active ingestion for the brief migration, then resume it after completion.
With your existing dedicated MLB2027 connection string in the local shell:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine init-db
.\.venv\Scripts\python.exe -m mlb_engine import-free-odds --provider fastballapi --file data/odds/inbox/fastball-401569531.json --confirm-data-rights --load-sql
```

Repeat the **same local import command**, not the HTTP request. SQL should
report `inserted` the first time and `unchanged` the second. An existing
file with inconsistent parser version or counts is refused, not overwritten.
Each import inserts all staging rows in one transaction and checks counts
before commit. This is a count reconciliation, not a full DB row-content hash.

```sql
SELECT * FROM market.StagingCoverage ORDER BY provider, season, quote_kind;
SELECT provider, source_sha256, imported_at_utc, event_count, quote_count, rejection_count
FROM market.SourceImport ORDER BY imported_at_utc DESC;
```

Coverage view counts observations, not unique games; overlapping source
files preserve separate evidence, which will require reconciliation.
The SBR source event locator is file-scoped only, not a fabricated provider
ID. All timestamps are normalized to UTC. Local import timestamps are not
quote timestamps. Keep the same archive root for all imports.

Under `data/odds/archive/<provider>/<sha256>/` the exact original
`source.json` remains immutable alongside versioned `events.csv`,
`quotes.csv`, `rejections.csv` and `manifest.json` in the
`free_moneyline_v1/` subfolder. Manifest hashes describe normalized
artifacts. The archive survives invalid payloads and SQL errors; normalization
and loading can be repeated offline. Invalid JSON, duplicate object keys or
unsupported envelopes fail closed. Rejected rows are not staged as prices.
A report with zero accepted quotes returns nonzero and is not loaded.

## Timing and evaluation restrictions

* FastballAPI `captured_at` is a source archive capture time, not proof of
  an exchangeable price or the bookmaker's exact update/publication time.
  Snapshots at or after the provider start are excluded conservatively.
  Duplicate book identities/capture times are quarantined and prices must
  be two valid American integer prices from the same book and observation.
* SBR `opening_untimed` and `current_untimed` always have NULL capture
  timestamp. Never infer one from game start, download date or line label.
  Current is not treated as verified closing.
* **No staged quote is yet eligible for backtesting.** The [offline identity
  matcher](market-matching.md) adds explicit team aliases, orientation checks,
  event/canonical game matching, ambiguous doubleheader quarantine and
  cross-file identity checks. Quote reconciliation, actual first-pitch
  timestamp verification and common forecast-cutoff selection are still pending.
  A matched timestamped price must be known by that cutoff and strictly
  before actual first pitch, with a recorded freshness policy. Missing
  odds remain missing; never fill them with later quotes.
* For valid same-book quotes, the later evaluation will compute no-vig
  probabilities and use the same matched cohort for model comparisons.
  Simulated results must remain clearly separated from actual wagering.

Run `python -m unittest discover -s tests -v` with `PYTHONPATH=src`.
An additional opt-in SQL Server integration test verifies migration replay,
staging idempotence and the database's capture-time constraint using a
disposable `*_test` database. It is not a substitute for testing a permitted
real provider sample and the eventual point-in-time matching logic.
