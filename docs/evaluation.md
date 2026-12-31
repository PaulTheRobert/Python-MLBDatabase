# Unified daily probability comparison

Development-only evaluator `daily_probability_comparison_v1` compares three
fixed baselines using one shared forecast cohort: training-season mean home
win rate, daily Elo, and a logistic regression trained on team statistics.
Each has an identical daily cutoff, target game and result in the evaluation.
No odds data or market edge is claimed by this command.

## New versioned feature export

Pause concurrent database ingestion/materialization first. Example:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine export-team-features --job season-2024 --daily-cutoff --output-dir data/features/2024-daily
```

`team_history_daily_v1` recalculates the rolling features using the earliest
reconstructed game cutoff on each official date (including source games with
known cutoff but no binary target), strictly earlier official dates and
strictly earlier availability proxies. The source revision CSV retains each
game's individual reconstructed cutoff. All feature rows for one date share
the daily cutoff. The loader independently verifies this equality from the
hash-checked lineage and refuses nonmonotonic days; old individual-cutoff
exports cannot be substituted. The original `team_history_v1` remains
available for existing commands.

## Synthetic smoke

Run in a separate checkout/environment or after pausing ingestion.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[model]" --no-build-isolation
.\.venv\Scripts\python.exe -m mlb_engine smoke-evaluation --output-dir data/models/evaluation-synthetic
```

Artificial training and validation seasons have 336 games each. Metrics are
synthetic engineering checks, not evidence of baseball prediction skill.

## Development comparison

After producing reconciled daily exports for chronological training and
validation seasons (2024 and earlier):

```powershell
.\.venv\Scripts\python.exe -m mlb_engine evaluate-models `
    --train-dir data/features/2021-daily `
    --train-dir data/features/2022-daily `
    --train-dir data/features/2023-daily `
    --validation-dir data/features/2024-daily `
    --output-dir data/models/daily-comparison-v1
```

The model fits preprocessing, constant and logistic parameters once using
only training rows with a completion proxy strictly before the earliest
validation cutoff; excluded training labels are counted. No validation
labels are used to optimize parameters. Elo uses fixed parameters and
updates within each validation season only as past results qualify;
it resets each season. The validation cohort is identical for all models,
including targets with no valid later completion proxy (those targets
can be evaluated retrospectively but cannot update Elo).

The output has label-free predictions with source game hashes, a separate
outcome ledger, daily counts, portable model configuration and a report with
paired log loss, Brier, accuracy and calibration on the same games and
by validation season. Input/output hashes and coverage are recorded.
A fresh output directory is required.

2025 and 2026 are reserved; the command refuses them. A separate frozen
evaluator and prospective 2027 ledger remain necessary. Historical final
feed corrections, target schedule and completion proxies are not actual
historical publication records. Independently sourced timestamped market
quotes must later be joined as of this common forecast cutoff, never
using subsequent closing quotes in place of contemporaneous quotes.
