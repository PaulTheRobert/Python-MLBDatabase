"""Conservative retrospective team-game features; not a true as-of replay."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from . import backfill, db, quality

SPEC_VERSION = "team_history_v1"
DAILY_SPEC = "team_history_daily_v1"
DAILY_POLICY = "earliest_reconstructed_game_cutoff_on_official_date"
WINDOWS = (5, 10, 20)
AVAILABILITY_LAG = timedelta(hours=1)
METRICS = ("runs_for", "runs_against", "hits", "home_runs", "walks", "strikeouts")
META_COLUMNS = ("game_pk", "season", "official_date", "cutoff_utc",
                "home_team_id", "away_team_id", "home_win")
SIDE_FEATURES = ("prior_games", "prior_win_pct", *(
    key for window in WINDOWS for key in
    (f"last{window}_games", f"last{window}_win_pct",
     *(f"last{window}_{metric}_per_game" for metric in METRICS))
))
FEATURE_COLUMNS = tuple(f"{side}_{feature}" for side in ("home", "away") for feature in SIDE_FEATURES)

# Only current boxscore revisions for eligible games in the persisted job.
# An incomplete job is usable solely for explicitly labeled smoke tests.
SOURCE_SQL = """
SELECT g.game_pk, g.season, g.official_date, g.scheduled_start_utc,
       g.home_team_id, g.away_team_id, g.home_runs, g.away_runs, g.payload_sha256,
       firstplay.start_utc AS first_play_utc, lastplay.end_utc AS last_play_utc,
       lastplay.is_complete AS last_play_complete, ends.max_end_utc,
       h.bat_hits AS home_hits, h.bat_home_runs AS home_home_runs,
       h.bat_walks AS home_walks, h.bat_strikeouts AS home_strikeouts,
       a.bat_hits AS away_hits, a.bat_home_runs AS away_home_runs,
       a.bat_walks AS away_walks, a.bat_strikeouts AS away_strikeouts
FROM raw.BackfillGame q
JOIN baseball.Game g ON g.game_pk=q.game_pk
JOIN baseball.TeamGameStats h ON h.game_pk=g.game_pk AND h.side='home' AND h.team_id=g.home_team_id
JOIN baseball.TeamGameStats a ON a.game_pk=g.game_pk AND a.side='away' AND a.team_id=g.away_team_id
OUTER APPLY (SELECT TOP (1) p.start_utc FROM baseball.Play p
             WHERE p.game_pk=g.game_pk ORDER BY p.at_bat_index) firstplay
OUTER APPLY (SELECT TOP (1) p.end_utc,p.is_complete FROM baseball.Play p
             WHERE p.game_pk=g.game_pk ORDER BY p.at_bat_index DESC) lastplay
OUTER APPLY (SELECT MAX(p.end_utc) AS max_end_utc FROM baseball.Play p
             WHERE p.game_pk=g.game_pk) ends
WHERE q.job_name=? AND q.is_eligible=1 AND q.game_type='R' AND g.game_type='R'
ORDER BY g.official_date,g.game_pk
"""


@dataclass(frozen=True)
class TeamHistory:
    game_pk: int
    season: int
    team_id: int
    official_date: date
    available_after: datetime
    win: int
    runs_for: int
    runs_against: int
    hits: int | None
    home_runs: int | None
    walks: int | None
    strikeouts: int | None


def target_cutoff(game: dict) -> datetime | None:
    first, scheduled = game["first_play_utc"], game["scheduled_start_utc"]
    if first is None or scheduled is None:
        return None
    # Use an earlier actual first-play time if a retrospective schedule has
    # been shifted. Neither timestamp establishes historical publication time.
    return min(first, scheduled)


def availability(game: dict) -> datetime | None:
    # A terminal timestamp is required; using an earlier recorded play as the
    # completion proxy could leak results from a resumed/suspended game.
    first, last, maximum = game["first_play_utc"], game["last_play_utc"], game["max_end_utc"]
    if first is None or last is None or maximum is None or not game["last_play_complete"]:
        return None
    if last <= first or maximum < last:
        return None
    return maximum + AVAILABILITY_LAG


def mean(values: list[int | None]) -> float | None:
    return None if not values or any(v is None for v in values) else round(sum(values) / len(values), 8)


def summarize_team(history: list[TeamHistory], game: dict, cutoff: datetime) -> dict:
    # Never use official same-day results, even in the second game of a
    # doubleheader. Sort the eligible history by reconstructed availability,
    # not by the nominal date of a potentially suspended game.
    prior = sorted((h for h in history if h.season == game["season"]
                    and h.game_pk != game["game_pk"]
                    and h.official_date < game["official_date"]
                    and h.available_after < cutoff),
                   key=lambda h: (h.available_after, h.official_date, h.game_pk))
    result = {"prior_games": len(prior), "prior_win_pct": mean([h.win for h in prior])}
    for window in WINDOWS:
        sample = prior[-window:]
        result[f"last{window}_games"] = len(sample)
        result[f"last{window}_win_pct"] = mean([h.win for h in sample])
        for metric in METRICS:
            result[f"last{window}_{metric}_per_game"] = mean([getattr(h, metric) for h in sample])
    return result


def build(games: list[dict], *, daily_cutoff=False) -> tuple[list[dict], list[dict], dict]:
    histories = defaultdict(list)
    inputs, rows = [], []
    if len({g["game_pk"] for g in games}) != len(games):
        raise ValueError("Duplicate source gamePk")
    counters = dict(source_games=len(games), history_eligible_games=0,
                    missing_completion_proxy=0, missing_cutoff=0, tied_games=0)
    day_cutoffs = {}
    if daily_cutoff:
        for g in games:
            cutoff = target_cutoff(g)
            if cutoff is not None:
                key = (g["season"], g["official_date"])
                day_cutoffs[key] = min(cutoff, day_cutoffs.get(key, cutoff))
        # Refuse anomalous nonmonotonic daily windows, rather than carrying
        # model state backwards into an earlier timestamp.
        for season in {s for s, _ in day_cutoffs}:
            ordered = [v for (s, _), v in sorted(day_cutoffs.items()) if s == season]
            if any(a >= b for a,b in zip(ordered, ordered[1:])):
                raise ValueError("Daily replay cutoffs must increase strictly")
    for g in sorted(games, key=lambda g: (g["official_date"], g["game_pk"])):
        end = availability(g)
        cutoff = target_cutoff(g)
        tied = g["home_runs"] == g["away_runs"]
        usable = end is not None and not tied
        counters["missing_completion_proxy"] += int(end is None)
        counters["missing_cutoff"] += int(cutoff is None)
        counters["tied_games"] += int(tied)
        counters["history_eligible_games"] += int(usable)
        inputs.append({"game_pk": g["game_pk"], "season": g["season"],
                       "official_date": g["official_date"].isoformat(),
                       "payload_sha256": g["payload_sha256"].strip(),
                       "cutoff_utc": utc_text(cutoff), "available_after_utc": utc_text(end),
                       "history_eligible": int(usable), "target_eligible": int(cutoff is not None and not tied)})
        if usable:
            for side, other in (("home", "away"), ("away", "home")):
                tid = g[f"{side}_team_id"]
                histories[tid].append(TeamHistory(
                    g["game_pk"], g["season"], tid, g["official_date"], end,
                    int(g[f"{side}_runs"] > g[f"{other}_runs"]),
                    g[f"{side}_runs"], g[f"{other}_runs"],
                    *(g[f"{side}_{metric}"] for metric in ("hits", "home_runs", "walks", "strikeouts"))))
    for g in sorted(games, key=lambda g: (g["official_date"], g["game_pk"])):
        cutoff = target_cutoff(g)
        if cutoff is None or g["home_runs"] == g["away_runs"]:
            continue
        if daily_cutoff:
            cutoff = day_cutoffs[(g["season"], g["official_date"])]
        row = {k: g[k] for k in ("game_pk", "season", "home_team_id", "away_team_id")}
        row.update(official_date=g["official_date"].isoformat(), cutoff_utc=utc_text(cutoff),
                   home_win=int(g["home_runs"] > g["away_runs"]))
        for side in ("home", "away"):
            features = summarize_team(histories[g[f"{side}_team_id"]], g, cutoff)
            row.update({f"{side}_{k}": v for k,v in features.items()})
        rows.append(row)
    counters["target_rows"] = len(rows)
    counters["targets_without_both_teams_prior_games"] = sum(
        row["home_prior_games"] == 0 or row["away_prior_games"] == 0 for row in rows)
    return rows, inputs, counters


def utc_text(value: datetime | None) -> str | None:
    # SQL Server datetime2 is stored as naive UTC.
    return value.isoformat(timespec="microseconds") + "Z" if value is not None else None


INPUT_COLUMNS = ("game_pk", "season", "official_date", "payload_sha256", "cutoff_utc",
                 "available_after_utc", "history_eligible", "target_eligible")


def write_csv(path: Path, columns: tuple, rows: list[dict]) -> dict:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return {"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "rows": len(rows)}


def write_export(destination: Path, games: list[dict], report: dict, *, smoke_test: bool, daily_cutoff=False) -> dict:
    rows, inputs, counts = build(games, daily_cutoff=daily_cutoff)
    if not rows:
        raise ValueError("No usable target rows; inspect source game timestamps and scope")
    destination = destination.resolve()
    if destination.exists():
        raise ValueError("Output directory already exists; choose a fresh export directory")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mlb-feature-", dir=destination.parent) as tmp:
        staged = Path(tmp) / "export"
        staged.mkdir()
        manifest = {
            "feature_spec": DAILY_SPEC if daily_cutoff else SPEC_VERSION, "availability_mode": "retrospective_proxy_not_point_in_time",
            "smoke_test_only": smoke_test, "job_name": report["job_name"],
            "start_date": report["start_date"], "end_date": report["end_date"],
            "internal_audit_status": report["status"], "eligible": report["counts"]["eligible"],
            "excluded": report["counts"]["excluded"],
            "archive_verification": report["archive_verification"],
            "independent_verification": False,
            "rolling_windows": list(WINDOWS), "availability_lag_minutes": 60,
            "same_official_date_excluded": True, "season_reset": True,
            "history_order": "availability_timestamp_then_official_date_then_game_pk",
            "null_encoding": "empty_csv_cell", "label": "home_win",
            "feature_columns": list(FEATURE_COLUMNS),
            "identifier_columns": list(META_COLUMNS[:-1]), "counts": counts,
            "artifacts": [write_csv(staged/"team_features.csv", META_COLUMNS+FEATURE_COLUMNS, rows),
                          write_csv(staged/"source_revisions.csv", INPUT_COLUMNS, inputs)],
        }
        if daily_cutoff:
            manifest["cutoff_policy"] = DAILY_POLICY
        (staged/"manifest.json").write_text(json.dumps(manifest, indent=2)+"\n", encoding="utf-8")
        # No overwrite of previous exports; rename the completed directory.
        if destination.exists():
            raise ValueError("Output directory already exists")
        os.rename(staged, destination)
    return {"output_dir": str(destination), **manifest}


def export(name: str, raw_dir: Path, destination: Path, *, allow_incomplete=False, daily_cutoff=False) -> dict:
    # Run only while ingestion is stopped. SQL and filesystem checks occur
    # before the extraction transaction, not as a single global snapshot.
    name = backfill.job_name(name)
    report = quality.audit(name, raw_dir, verify_hashes=not allow_incomplete)
    if report["game_type"] != "R":
        raise ValueError("Only regular-season jobs are supported")
    start, end = date.fromisoformat(report["start_date"]), date.fromisoformat(report["end_date"])
    full_year = start == date(start.year, 1, 1) and end == date(start.year, 12, 31)
    if report["status"] == "error":
        raise ValueError("Resolve warehouse integrity errors before feature export")
    if not allow_incomplete and (report["status"] != "queue_reconciled" or not full_year):
        raise ValueError("Use a fully reconciled calendar-year job, or --allow-incomplete for smoke testing only")

    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;")
        cursor.execute(SOURCE_SQL, name)
        cols = [x[0] for x in cursor.description]
        games = [dict(zip(cols, row)) for row in cursor.fetchall()]
        conn.commit()
    if len(games) != report["counts"]["current_boxscores"]:
        raise ValueError("Current boxscore count changed or extraction is incomplete; pause ingestion and rerun")
    if any(g["season"] != start.year for g in games):
        raise ValueError("Source contains games outside the job's season")
    return write_export(destination, games, report, smoke_test=allow_incomplete, daily_cutoff=daily_cutoff)
