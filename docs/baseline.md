# Offline probability benchmarks — team_difference_logistic_v1

Use this before implementing more complex pitchers, lineups, or sportsbook
comparisons. The baseline is a fixed logistic model, not an optimized
system or recommendation to place wagers. It consumes the
`team_history_v1` retrospective feature export described in
[features.md](features.md). It does not connect to the database or the network.

## Dependency and synthetic smoke test

Install the optional modeling dependency **only when the ingestion process is
paused or from a separate clone/virtual environment**:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[sqlserver,model]" --no-build-isolation
.\.venv\Scripts\python.exe -m mlb_engine smoke-baseline --output-dir data/models/synthetic-smoke
```

The smoke command builds deterministic synthetic games, constructs and verifies
feature artifacts, trains a model, evaluates on a later synthetic season and
writes a report. Synthetic results are only a code-path check; they say
nothing about MLB predictive skill. All synthetic models and reports are
explicitly marked synthetic_only. Production development refuses all
smoke-test feature exports. No actual game data is required for the smoke test.

## Development protocol

The normal command requires reconciled, full-calendar-year regular-season
feature exports (with their two CSV files, manifest, and archive hash audit)
for training and validation. It verifies input SHA-256s, exact allowlisted
columns, counts, binary labels, unique game IDs, matching source lineage and
a strict chronological separation. It refuses multiple copies of a season,
overlapping game IDs, partial artifacts or train/validation overlap.

Example once the historical data exists:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine train-baseline `
    --train-dir data/features/2017 `
    --train-dir data/features/2018 `
    --train-dir data/features/2019 `
    --train-dir data/features/2020 `
    --train-dir data/features/2021 `
    --train-dir data/features/2022 `
    --validation-dir data/features/2023 `
    --validation-dir data/features/2024 `
    --output-dir data/models/team-baseline-v1
```

Use fewer earlier seasons initially for an engineering trial if available.
**2025 and 2026 are reserved.** This development workflow refuses them as
training or validation inputs. A later separate frozen evaluation procedure
will consume those years with no tuning on held-out outcomes. Independent
source reconciliation is still needed for the historical exports; each input
manifest's verification state is carried into the model report.

## Models

- **Constant benchmark:** the mean home-win label over training games.
- **Logistic regression:** one feature difference for each team-history metric
  (home minus away), plus one missingness indicator for each difference. A
  difference is missing if either side is missing. Fill missing differences
  with training-only medians (0 when the entire training column is missing).
  Mean-centering and scaling use training-only values; constant variables use
  scale 1. Predictions on validation use frozen preprocessing. The model uses
  scikit-learn's fixed C=1 logistic regression, lbfgs solver, max_iter=1000;
  convergence warnings fail the run. Identifiers and target labels are not
  predictor columns. This experiment has no hyperparameter search.

Metrics on the identical validation rows: mean log loss (primary), Brier score,
accuracy at a 0.5 threshold, overall probability-vs-outcome rates, and
ten probability calibration buckets. Report the improvements in log loss and
Brier score relative to the constant model (positive means logistic is better).
Results also break down by validation season. No model adjustment is made
using validation errors inside a run. A separate holdout workflow is needed
before claiming independent performance.

## Artifacts

- model.json: model and feature spec versions; ordered predictor names,
  medians, means, scales, logistic coefficients and intercept, constant
  benchmark, package version, configuration and synthetic flag. No executable
  pickle required; the portable scorer is checked against sklearn in tests.
- validation_predictions.csv: game identity, timestamp, label and both
  validation probabilities; no sportsbook prices or simulated wagers.
- report.json: train/validation season provenance including input manifests and
  hashes, metrics, calibration, assumptions, artifact digests and synthetic
  status.

Outputs are local directories under data/models by convention, ignored by
Git. A new directory is required. The pipeline uses the local current-revision
historical features; availability and publication-date limitations still
apply. No true pregame information snapshot, prospective forecast ledger,
closing-line comparison, market calibration, or evidence of a sportsbook
advantage exists yet.
