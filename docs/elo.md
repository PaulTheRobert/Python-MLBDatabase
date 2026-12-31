# Daily historical replay — daily_elo_v1

This is an offline development benchmark, not a true historical publication
replay or a frozen holdout evaluator. It uses the hash-checked
[team feature export](features.md) and shares the
[baseline](baseline.md) development boundary (2024 and earlier). The 2025
and 2026 seasons remain reserved. Do not tune using their results. No SQL
Server connection, sportsbook API, or modeling dependency is needed for replay.

## Synthetic smoke test

From the repository root, while ingestion is paused or from a separate checkout:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine smoke-elo --output-dir data/models/elo-synthetic
```

The test constructs artificial 2023 data, 84 days and 336 games. It checks the
offline artifact path and reports synthetic metrics, not MLB forecasting skill.
Choose a new output directory for each run.

## Development replay

After an earlier season has a reconciled, SHA-256 verified feature export:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine replay-elo --feature-dir data/features/2024 --output-dir data/models/elo-2024-v1
```

**Initial fixed configuration (not fitted or optimized):** team ratings start
at 1500 every season, home advantage 40 points, K=20, scale 400. The home
probability is 1/(1+10^(-(home-away+40)/400)); each settled game adds
K*(actual home win - original forecast probability) to the home team's
rating and subtracts the same from the away rating. No run-margin adjustment.
The comparison constant is the equal-rating probability of approximately
55.7%, fixed before seeing development outcomes.

### Temporal contract

- All eligible targets on one official date are predicted at the **earliest
  reconstructed target cutoff** on that date, not on an observed morning
  schedule snapshot. Each row retains its individual reconstructed cutoff.
- Daily cutoffs must strictly increase with official date. Nonmonotonic
  input is rejected instead of carrying future state backward.
- Only previously forecast games on strictly earlier official dates may
  update ratings, with the source's reconstructed availability timestamp
  strictly before the current daily cutoff (not equal).
- Delayed settlements use the original forecast probability. No same-day
  result changes another game's prediction, even in doubleheaders. Suspended
  games wait until the availability proxy after recorded completion.
- Targets with missing completion evidence can be forecast and evaluated
  but cannot update ratings. Source games with missing target cutoffs (even
  when otherwise history-eligible) cannot update Elo because no trustworthy
  target probability exists; report this coverage gap. No fabricated data.
- The outcome label is never a prediction input. A separate retrospective
  result ledger supplies labels for replay settlement and evaluation.
- Ratings reset each season. No year-to-year prior regression, park/neutral
  site adjustment, pitcher/lineup information or market prices yet.

The logistic baseline currently uses individual reconstructed game cutoffs;
do not compare its metrics directly with the daily Elo replay unless the
forecast cutoffs and evaluated games are aligned. A future frozen evaluator
should apply both at one common forecast policy and holdout protocol.

## Artifacts

The exporter requires a new directory and stages files before publishing them.
These are local research artifacts, not a genuine immutable pregame ledger.

- `predictions.csv`: one forecast per target, both team ratings, games known,
  probability, forecast cutoff and target cutoff; no outcome label.
- `outcomes.csv`: outcome, availability proxy, rating-update eligibility,
  actual simulated settlement day and delta (blank until applied; eligible
  results still pending at the last forecast have no settlement delta).
- `daily.csv`: one row per replay day, cutoff, counts of forecasts and
  newly/cumulatively applied prior results.
- `report.json`: exact fixed parameters, input manifest and artifact digests,
  coverage, limitations, paired log loss, Brier score, accuracy and
  calibration buckets for the fixed constant and Elo on identical targets.

The current final historical feed and reconstructed schedule can contain
later corrections. The replay estimates historical information availability
but cannot establish true timestamped publication history or sportsbook
advantage. Held-out and prospective evaluations are separate future work.
