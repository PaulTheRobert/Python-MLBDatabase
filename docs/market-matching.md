# Development-only historical event matching

`market_game_identity_v1` links normalized provider events to canonical MLB
`gamePk` identities, and does **not** select quotes or evaluate a model. It
adds no migration, network request, betting recommendation, or SQL write.
Only 2021–2024 regular-season games are supported. The 2025 and 2026 holdouts
remain locked; no scores, outcomes, odds values or market performance metrics
are exported by the matcher. All inputs and outputs containing real provider
material should stay under ignored local `data/` paths; do not share raw odds.

## While historical ingestion is running: synthetic test only

Use a separate checkout and shell so ingestion can continue with its original
source code and virtual environment. No Python dependencies beyond the existing
engine are needed for the offline test:

```powershell
$env:PYTHONPATH = "$PWD\src"
py -3.12 -m mlb_engine smoke-match-odds --output-dir data/odds/matches/synthetic-smoke
```

This makes a fictional event with real team names and a fictitious MLB game
ID, builds a synthetic catalog, archives and revalidates the fictional quote
and matches it. Expect `synthetic_only: true`, `matched_events: 1`,
`distinct_games: 1`, `eligible_for_point_in_time_evaluation: false`, and
`quotes_reconciled: false`. Never use this directory in a real analysis.

## After all warehouse ingestion/materialization is paused

Export the identity-only catalog from the existing database and shared raw
archive in a new output directory. This is a read-only operation, requiring
a full-calendar-year job named `season-YYYY`, successful boxscores and an
internal SHA-256 reconciliation. The exporter checks the job scope before
running the audit and refuses years outside 2021–2024.

```powershell
$raw = "C:\path\to\shared\data\raw"
py -3.12 -m mlb_engine --raw-dir "$raw" export-market-games --season 2024 --output-dir data/odds/catalogs/2024
```

The audit and identity export are two separate read transactions, not one
atomic snapshot across the SQL database and archive. Do not run concurrently
with load, materialization, archive maintenance or correction operations.
The command checks the eligible count against canonical identity rows, and
writes `games.csv` and a hash-bearing `manifest.json`. No results or score
fields are included in the CSV. Review excluded schedule entries and
independently verify completeness if needed: the catalog represents the
reconciled final-game queue, not an independent schedule census or proof of
what the schedule looked like at forecast time. Nonfinal and cancelled games
are not candidates. The audit flags legitimate excluded games for review.

## Match permitted imports, fully offline

Use data already imported as described in [free-odds.md](free-odds.md).
Do not request more provider data just to repeat the test. Choose the
`free_moneyline_v1` subfolder beneath the original source archive's provider
and SHA-256 folder. For example, if one permitted FastballAPI file has already
been imported, use its reported `source_sha256`:

```powershell
$sourceSha = "<source_sha256 from import-free-odds>"
$importDir = "data/odds/archive/fastballapi/$sourceSha/free_moneyline_v1"
py -3.12 -m mlb_engine match-free-odds --import-dir "$importDir" --catalog-dir data/odds/catalogs/2024 --confirm-data-rights --output-dir data/odds/matches/2024-pilot
```

Use absolute input paths if the import resides in a different checkout or
archive root. Repeat `--import-dir` and `--catalog-dir` for multiple imports
and development seasons in the **same** matching run, to detect conflicts
across files. A duplicate source or catalog is refused. Existing output
folders are never overwritten. The command reparses exact archived provider
bytes, validates source digest, size, normalized artifact digests and bytes,
and checks catalog hash, scope and counts. It does not need a connection string
or query SQL. It returns nonzero when there are no matched events, but writes
the diagnostic report when accepted source events exist. A partially matched
run returns zero; always review the status counts and quarantined rows.

## Matching policy (fixed v1)

1. Resolve each exact normalized whole team name using a versioned alias
   allowlist covering all 30 MLB IDs. Unicode compatibility normalization,
   casefolding and whitespace collapsing are the only automatic name changes.
   Examples: LA Dodgers, St Louis Cardinals, SF Giants. Cleveland Indians is
   supported in 2021 and Cleveland Guardians in 2022–2024. Unknown names,
   both aliases resolving to the same team, and out-of-scope years are
   quarantined. No fuzzy join, generic city alias or guessed provider ID.
2. Require a canonical regular-season game with the same ordered home and away
   IDs and official date. A one-day adjacent date is allowed only when the
   provider date equals both UTC start dates (not an arbitrary date shift).
   Require provider and canonical scheduled starts to differ by at most 60
   minutes. The tolerance is a provisional engineering choice, not a measured
   error distribution or a quote freshness rule. A reversed candidate is not
   auto-swapped; it is quarantined, as is competition between possible matches.
3. If multiple same-date ordered games exist (e.g. doubleheaders), a unique
   exact start is required and another candidate inside the tolerance makes
   the event ambiguous even if one starts exactly at the reported time.
   A nearby but non-exact start cannot disambiguate a doubleheader. There is
   no nearest-game guess or arbitrary ordering tie-break.
4. A reused provider ID within one run cannot map to different games or have
   a mixture of matched and unmatched observations. Multiple distinct IDs
   pointing to the same provider/game, or multiple events in one source file
   mapping to the same game, are quarantined. The provider's ID is never
   interpreted as `gamePk`. Across distinct providers, identical canonical
   matches are allowed; repeated compatible same-provider observations across
   files remain separate evidence (`matched_source_event_count`). No quotes
   are deduplicated, selected or merged. Supply all relevant imports in one
   run; conflicts across separate runs will not be detected automatically.

The output `matches.csv` has one row per accepted normalized event. Its key
is `(provider, source_sha256, event_ordinal)`. `provisional_game_pk` records
an initial candidate before cross-file checks; use only nonempty `game_pk`
with `status=matched` for a later identity join. `candidate_game_pks` lists
candidate IDs for diagnostic review, not an alternative match. Canonical
payload SHA-256, start delta, original event fields, counts, initial/final
status and overlapping source-event count are included. Unmatched rows have
no final game ID or game hash. No moneyline prices appear in this file.
`manifest.json` records source and catalog hashes, match counts, unique game
coverage, overlapping groups and a digest of `matches.csv`. A `matched`
status establishes a candidate identity under this policy, **not** proof of
price timing, historical completeness, or a market edge.

## Explicitly still pending

- Validate provider aliases and schedule matching against a permitted real
  sample (no live provider or SQL Server validation was done for v1).
- Select and reconcile book/quote revisions across archives; handle conflicts
  rather than preferring the latest or better price automatically.
- Verify actual first pitch independently of scheduled start, apply the common
  model forecast cutoff, establish a quote freshness policy, and exclude all
  untimed lines from point-in-time comparisons. Historical final schedule
  timestamps may reflect corrections or rescheduling; source capture is not
  automatically a publication timestamp.
- Reconcile independently, freeze the specifications, and eventually compare
  on an identical eligible forecast cohort. The matcher never unlocks holdouts
  or declares any quote point-in-time eligible.
