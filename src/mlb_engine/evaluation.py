"""Compare fixed probability baselines on one daily-cutoff cohort."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from . import baseline, elo, features

SPEC = "daily_probability_comparison_v1"
PREDICTORS = ("p_home_constant", "p_home_elo", "p_home_logistic")
PREDICTION_COLUMNS = (
    "game_pk", "season", "official_date", "cutoff_utc", "target_cutoff_utc",
    "home_team_id", "away_team_id", "payload_sha256",
    "home_rating", "away_rating", "home_results_known", "away_results_known",
    *PREDICTORS,
)
OUTCOME_COLUMNS = ("game_pk", "season", *elo.RESULT_COLUMNS[1:])
DAILY_COLUMNS = ("season", *elo.DAILY_COLUMNS)
require = baseline.require


def metrics(predictions, outcomes):
    labels = {r["game_pk"]: r["home_win"] for r in outcomes}
    require(len(labels) == len(outcomes) == len(predictions)
            and set(labels) == {r["game_pk"] for r in predictions},
            "Evaluation predictions and outcomes must be paired one-to-one")
    ys = [labels[r["game_pk"]] for r in predictions]
    results = {name.removeprefix("p_home_"): baseline.metric_summary(ys, [r[name] for r in predictions])
               for name in PREDICTORS}
    anchor = results["constant"]
    return {"models": results, "improvement_vs_constant": {
        name: {"log_loss": anchor["log_loss"] - result["log_loss"],
               "brier_score": anchor["brier_score"] - result["brier_score"]}
        for name, result in results.items() if name != "constant"}}


def prepare_training(train, validation):
    t, v = baseline.split(train, validation)
    first = baseline.parse_cutoff(v[0]["cutoff_utc"])
    lineage = {gid: source for d in train for gid, source in d.lineage.items()}
    kept = []
    for r in t:
        source = lineage[r["game_pk"]]
        available = baseline.parse_cutoff(source["available_after_utc"]) if source["available_after_utc"] else None
        individual = baseline.parse_cutoff(source["cutoff_utc"])
        if source["history_eligible"] == "1":
            require(available is not None and available > individual, "Invalid training outcome availability")
            if available < first:
                kept.append(r)
    require({r["home_win"] for r in kept} == {0,1},
            "Training needs both outcomes available before first validation cutoff")
    return kept, {"candidate_training_targets": len(t), "eligible_training_targets": len(kept),
                  "excluded_unavailable_training_labels": len(t)-len(kept),
                  "first_validation_cutoff_utc": v[0]["cutoff_utc"]}


def compare(train, validation, output: Path, *, synthetic=False):
    dest = output.resolve()
    require(not dest.exists(), "Output directory already exists; choose a new directory")
    require(all(d.provenance.get("feature_spec") == features.DAILY_SPEC for d in train+validation),
            "Unified evaluation requires daily-cutoff feature exports")
    require(all(d.provenance.get("synthetic",False) == synthetic for d in train+validation),
            "Synthetic and historical dataset provenance must not be mixed")
    training, training_counts = prepare_training(train, validation)
    # Fit exactly once. All preprocessing/weights and the home win rate
    # use only prior seasons with known completion evidence.
    logistic = baseline.fit_model(training, feature_spec=features.DAILY_SPEC)
    constant = logistic["constant_home_win_rate"]
    predictions, outcomes, days = [], [], []
    coverage = {}
    for d in sorted(validation, key=lambda d:d.year):
        forecasts, results, daily, counts = elo.simulate(d)
        coverage[str(d.year)] = counts
        rows = {r["game_pk"]: r for r in d.rows}
        require(set(rows) == {p["game_pk"] for p in forecasts}
                and len(rows) == len(forecasts), "Elo/logistic target cohort mismatch")
        for p in forecasts:
            gid = p["game_pk"]
            row = rows[gid]
            require(p["daily_cutoff_utc"] == row["cutoff_utc"]
                    and p["official_date"] == row["official_date"]
                    and p["home_team_id"] == row["home_team_id"]
                    and p["away_team_id"] == row["away_team_id"], "Forecast cutoff or identity mismatch")
            prediction = {k:p[k] for k in ("game_pk", "season", "official_date", "target_cutoff_utc",
                                             "home_team_id", "away_team_id", "home_rating", "away_rating",
                                             "home_results_known", "away_results_known", "p_home_elo")}
            prediction.update(cutoff_utc=row["cutoff_utc"],
                              payload_sha256=d.lineage[gid]["payload_sha256"],
                              p_home_constant=constant,
                              p_home_logistic=baseline.probability(row, logistic, feature_spec=features.DAILY_SPEC))
            predictions.append(prediction)
        require(all(rows[r["game_pk"]]["home_win"] == r["home_win"] for r in results),
                "Elo/logistic outcome mismatch")
        outcomes.extend({**r, "season":d.year} for r in results)
        days.extend({**r, "season":d.year} for r in daily)
    predictions.sort(key=lambda r:(r["cutoff_utc"], r["game_pk"]))
    model = {"evaluation_spec": SPEC, "feature_spec": features.DAILY_SPEC,
             "cutoff_policy": features.DAILY_POLICY, "synthetic_only": synthetic,
             "training_seasons": sorted(d.year for d in train),
             "logistic": logistic, "constant_home_win_rate": constant, "elo_configuration": elo.RULES}
    report = {"evaluation_spec": SPEC, "feature_spec": features.DAILY_SPEC,
              "cutoff_policy": features.DAILY_POLICY,
              "development_only": True, "synthetic_only": synthetic,
              "reserved_evaluation_seasons": [2025, 2026],
              "availability_mode": "retrospective_proxy_not_point_in_time",
              "training": training_counts, "validation_games": len(predictions),
              "training_inputs": [d.provenance for d in sorted(train, key=lambda d:d.year)],
              "validation_inputs": [d.provenance for d in sorted(validation, key=lambda d:d.year)],
              "coverage_by_season": coverage, "overall": metrics(predictions, outcomes),
              "by_validation_season": {
                  str(d.year): metrics([p for p in predictions if p["season"] == d.year],
                                       [r for r in outcomes if r["season"] == d.year])
                  for d in validation},
              "limitations": [
                  "Development comparison, not frozen holdout or prospective evidence.",
                  "Retrospective daily cutoff and availability proxy, not timestamped publication history.",
                  "Logistic and constant frozen after training; Elo updates from eligible prior results.",
                  "No market quotes or odds-based metrics.",
                  "Synthetic outcomes are not MLB results." if synthetic else
                  "Independent historical source verification may be outstanding."]}
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mlb-evaluation-", dir=dest.parent) as tmp:
        stage = Path(tmp)/"export"
        stage.mkdir()
        model_data = (json.dumps(model, indent=2, allow_nan=False)+"\n").encode()
        (stage/"model.json").write_bytes(model_data)
        report["artifacts"] = [{"filename":"model.json", "sha256":baseline.sha(model_data)},
                               features.write_csv(stage/"predictions.csv", PREDICTION_COLUMNS, predictions),
                               features.write_csv(stage/"outcomes.csv", OUTCOME_COLUMNS, outcomes),
                               features.write_csv(stage/"daily.csv", DAILY_COLUMNS, days)]
        (stage/"report.json").write_text(json.dumps(report, indent=2, allow_nan=False)+"\n", encoding="utf-8")
        require(not dest.exists(), "Output directory already exists")
        os.rename(stage, dest)
    return {"output_dir":str(dest), **report}


def run(train_dirs, validation_dirs, output):
    def load(dirs):
        return [baseline.load_export(path, feature_spec=features.DAILY_SPEC) for path in dirs]
    return compare(load(train_dirs), load(validation_dirs), output)


def smoke(output: Path):
    with tempfile.TemporaryDirectory(prefix="mlb-evaluation-smoke-") as tmp:
        datasets = []
        for year in (2022, 2023):
            games = baseline.synthetic_games(year)
            report = {"job_name":f"synthetic-{year}", "start_date":f"{year}-01-01",
                      "end_date":f"{year}-12-31", "status":"incomplete",
                      "counts":{"eligible":len(games), "excluded":0},
                      "archive_verification":"synthetic_not_verified"}
            path = Path(tmp)/str(year)
            features.write_export(path, games, report, smoke_test=True, daily_cutoff=True)
            datasets.append(baseline.load_export(path, synthetic=True, feature_spec=features.DAILY_SPEC))
        return compare(datasets[:1], datasets[1:], output, synthetic=True)
