"""Offline, day-level Elo replay on audited retrospective feature exports."""
from __future__ import annotations

import heapq
import json
import math
import os
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from . import baseline, features

SPEC = "daily_elo_v1"
START_RATING = 1500.0
K_FACTOR = 20.0
HOME_ADVANTAGE = 40.0
SCALE = 400.0
RULES = {
    "initial_rating": START_RATING, "k_factor": K_FACTOR,
    "home_advantage_points": HOME_ADVANTAGE, "rating_scale": SCALE,
    "season_reset": True, "same_official_date_results_excluded": True,
    "forecast_cutoff": "earliest_reconstructed_target_cutoff_on_official_date",
    "availability_gate": "strictly_before_daily_cutoff",
    "settlement": "delta_from_original_daily_forecast_applied_when_available",
}
PREDICTION_COLUMNS = (
    "game_pk", "season", "official_date", "daily_cutoff_utc", "target_cutoff_utc",
    "home_team_id", "away_team_id", "home_rating", "away_rating",
    "home_results_known", "away_results_known", "p_home_elo", "p_home_constant",
)
RESULT_COLUMNS = (
    "game_pk", "home_win", "available_after_utc", "rating_update_eligible",
    "rating_update_applied_on", "rating_delta_home",
)
DAILY_COLUMNS = ("official_date", "daily_cutoff_utc", "predicted_games",
                 "newly_applied_results", "cumulative_applied_results")
require = baseline.require


@dataclass(frozen=True)
class ReplayGame:
    game_pk: int
    official_date: date
    target_cutoff: datetime
    forecast_cutoff: datetime
    home: int
    away: int
    outcome: int
    available_after: datetime | None
    history_eligible: bool


def utc_text(value: datetime | None) -> str | None:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z") if value else None


def home_probability(home: float, away: float) -> float:
    return baseline.sigmoid((home - away + HOME_ADVANTAGE) * math.log(10.0) / SCALE)


def prepare(dataset: baseline.Dataset) -> list[ReplayGame]:
    """Require the same hash-checked source lineage used by the feature loader."""
    require(dataset.year <= baseline.LAST_DEVELOPMENT_SEASON,
            "2025 and later are reserved for frozen evaluation, not development")
    require(bool(dataset.rows) and bool(dataset.lineage), "Replay requires target rows and verified source lineage")
    require(len(dataset.rows) == len({r["game_pk"] for r in dataset.rows}), "Duplicate replay target")
    games = []
    for row in dataset.rows:
        gid = row["game_pk"]
        source = dataset.lineage[gid]
        forecast_cutoff = baseline.parse_cutoff(row["cutoff_utc"])
        daily = dataset.provenance.get("feature_spec") == features.DAILY_SPEC
        cutoff = baseline.parse_cutoff(source["cutoff_utc"]) if daily else forecast_cutoff
        official = date.fromisoformat(row["official_date"])
        require(row["season"] == dataset.year == official.year, "Replay season mismatch")
        require(source["target_eligible"] == "1" and (daily or source["cutoff_utc"] == row["cutoff_utc"])
                and forecast_cutoff <= cutoff and source["official_date"] == row["official_date"], "Replay target/source mismatch")
        eligible = source["history_eligible"] == "1"
        available = (baseline.parse_cutoff(source["available_after_utc"])
                     if source["available_after_utc"] else None)
        require(not eligible or (available is not None and available > cutoff),
                f"Invalid history availability for game {gid}")
        require(row["home_win"] in (0, 1) and row["home_team_id"] != row["away_team_id"],
                "Invalid game result or participants")
        games.append(ReplayGame(gid, official, cutoff, forecast_cutoff, row["home_team_id"], row["away_team_id"],
                                row["home_win"], available, eligible))
    return games


def simulate(dataset: baseline.Dataset) -> tuple[list[dict], list[dict], list[dict], dict]:
    """Replay forecast days in chronological order; never settle at equal cutoff.

    Results remain queued until their reconstructed availability is strictly
    earlier than a later day's cutoff. Rating updates use the probability
    recorded when the game was forecast, not a new post-result probability.
    """
    by_day = defaultdict(list)
    for game in prepare(dataset):
        by_day[game.official_date].append(game)
    ratings = defaultdict(lambda: START_RATING)
    known = defaultdict(int)
    pending = []
    predictions, settlements, daily = [], {}, []
    game_by_id = {g.game_pk: g for games in by_day.values() for g in games}
    applied = 0
    previous_cutoff = None
    for day, games in sorted(by_day.items()):
        cutoff = min(g.forecast_cutoff for g in games)
        require(previous_cutoff is None or previous_cutoff < cutoff,
                "Daily replay cutoffs must increase strictly; inspect historical dates")
        previous_cutoff = cutoff
        newly_applied = 0
        # Only prior-official-date forecasts are in the queue. Forecasts
        # from this entire date are made before any of their outcomes enter it.
        while pending and pending[0][0] < cutoff:
            _, gid, g, forecast = heapq.heappop(pending)
            delta = K_FACTOR * (g.outcome - forecast)
            ratings[g.home] += delta
            ratings[g.away] -= delta
            known[g.home] += 1
            known[g.away] += 1
            newly_applied += 1
            applied += 1
            settlements[gid] = (day.isoformat(), delta)
        for g in sorted(games, key=lambda g: (g.target_cutoff, g.game_pk)):
            home, away = ratings[g.home], ratings[g.away]
            probability = home_probability(home, away)
            predictions.append({
                "game_pk": g.game_pk, "season": dataset.year, "official_date": day.isoformat(),
                "daily_cutoff_utc": utc_text(cutoff), "target_cutoff_utc": utc_text(g.target_cutoff),
                "home_team_id": g.home, "away_team_id": g.away,
                "home_rating": home, "away_rating": away,
                "home_results_known": known[g.home], "away_results_known": known[g.away],
                "p_home_elo": probability, "p_home_constant": home_probability(START_RATING, START_RATING),
            })
            # Queue the forecast and source identity, not a computed update.
            # Read the outcome for rating updates only after its gate passes.
            if g.history_eligible:
                heapq.heappush(pending, (g.available_after, g.game_pk, g, probability))
        daily.append({"official_date": day.isoformat(), "daily_cutoff_utc": utc_text(cutoff),
                      "predicted_games": len(games), "newly_applied_results": newly_applied,
                      "cumulative_applied_results": applied})
    # Attach outcomes only after every forecast has been generated.
    outcomes = []
    for p in predictions:
        g = game_by_id[p["game_pk"]]
        applied_on, delta = settlements.get(g.game_pk, (None, None))
        outcomes.append({
            "game_pk": g.game_pk, "home_win": g.outcome,
            "available_after_utc": utc_text(g.available_after),
            "rating_update_eligible": int(g.history_eligible),
            "rating_update_applied_on": applied_on, "rating_delta_home": delta,
        })
    coverage = {
        "source_games": len(dataset.lineage),
        "forecast_days": len(daily), "predicted_games": len(predictions),
        "source_games_without_target": len(dataset.lineage) - len(predictions),
        "history_eligible_without_target": sum(
            s["history_eligible"] == "1" and s["target_eligible"] == "0"
            for s in dataset.lineage.values()),
        "rating_updates_applied": applied,
        "rating_updates_pending_at_last_forecast": len(pending),
        "targets_without_eligible_rating_update": sum(not r["rating_update_eligible"] for r in outcomes),
        "predictions_with_either_team_unrated": sum(
            p["home_results_known"] == 0 or p["away_results_known"] == 0 for p in predictions),
    }
    return predictions, outcomes, daily, coverage


def evaluate(predictions: list[dict], outcomes: list[dict]) -> dict:
    labels = {r["game_pk"]: r["home_win"] for r in outcomes}
    ys = [labels[p["game_pk"]] for p in predictions]
    constant = baseline.metric_summary(ys, [p["p_home_constant"] for p in predictions])
    elo = baseline.metric_summary(ys, [p["p_home_elo"] for p in predictions])
    return {"constant": constant, "elo": elo,
            "log_loss_improvement": constant["log_loss"] - elo["log_loss"],
            "brier_improvement": constant["brier_score"] - elo["brier_score"]}


def write_replay(dataset: baseline.Dataset, output: Path, *, synthetic=False) -> dict:
    require(dataset.provenance.get("synthetic", False) == synthetic,
            "Synthetic and historical dataset provenance must not be mixed")
    dest = output.resolve()
    require(not dest.exists(), "Output directory already exists; choose a new directory")
    predictions, outcomes, daily, coverage = simulate(dataset)
    report = {
        "model_spec": SPEC, "feature_spec": features.SPEC_VERSION,
        "season": dataset.year, "synthetic_only": synthetic, "development_only": True,
        "availability_mode": "retrospective_proxy_not_point_in_time",
        "reserved_evaluation_seasons": [2025, 2026], "configuration": RULES,
        "input": dataset.provenance, "coverage": coverage,
        "overall": evaluate(predictions, outcomes),
        "limitations": [
            "Retrospective game times and corrected final feeds are not historical publication records.",
            "Daily cutoff derived from historical target times, not a recorded pregame schedule.",
            "No carried-over team ratings, lineup, starting pitcher, neutral-site or market features.",
            "No odds, true prospective forecast record or independent held-out evaluation.",
            "Synthetic results are only an engineering check." if synthetic else
            "Independent game source reconciliation may be outstanding.",
        ],
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mlb-elo-", dir=dest.parent) as tmp:
        stage = Path(tmp) / "export"
        stage.mkdir()
        report["artifacts"] = [
            features.write_csv(stage / "predictions.csv", PREDICTION_COLUMNS, predictions),
            features.write_csv(stage / "outcomes.csv", RESULT_COLUMNS, outcomes),
            features.write_csv(stage / "daily.csv", DAILY_COLUMNS, daily),
        ]
        (stage / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n",
                                           encoding="utf-8")
        require(not dest.exists(), "Output directory already exists")
        os.rename(stage, dest)
    return {"output_dir": str(dest), **report}


def run(feature_dir: Path, output: Path) -> dict:
    return write_replay(baseline.load_export(feature_dir), output)


def smoke(output: Path) -> dict:
    year = 2023
    games = baseline.synthetic_games(year)
    report = {"job_name": f"synthetic-{year}", "start_date": f"{year}-01-01",
              "end_date": f"{year}-12-31", "status": "incomplete",
              "counts": {"eligible": len(games), "excluded": 0},
              "archive_verification": "synthetic_not_verified"}
    with tempfile.TemporaryDirectory(prefix="mlb-elo-smoke-") as tmp:
        source = Path(tmp) / "features"
        features.write_export(source, games, report, smoke_test=True)
        return write_replay(baseline.load_export(source, synthetic=True), output, synthetic=True)
