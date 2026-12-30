"""Read-only warehouse reconciliation against a persisted backfill scope."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from . import backfill, db

# Current-revision joins only. Checkpoint hashes may legitimately differ from
# the current hash after a later official correction.
BOXCOUNTS = (
    ("TeamGameSnapshot", "team_count"), ("TeamBoxscore", "team_count"),
    ("PlayerGameSnapshot", "player_count"), ("VenueGameSnapshot", "venue_count"),
    ("BatterBoxscore", "batter_count"), ("PitcherBoxscore", "pitcher_count"),
)
MEASURES = ("start_speed", "pitch_type", "plate_x", "plate_z", "spin_rate",
            "x0", "y0", "z0", "launch_speed", "launch_angle")
BOX_SELECT = ",\n".join(
    f"(SELECT COUNT_BIG(*) FROM [baseball].[{table}] x WHERE x.game_pk=g.game_pk "
    f"AND x.payload_sha256=g.payload_sha256) AS {table}_count"
    for table, _ in BOXCOUNTS
)
MEASURE_SELECT = ", ".join(f"COUNT_BIG([{m}]) AS [{m}_present]" for m in MEASURES)
AUDIT_SQL = f"""
SELECT q.game_pk, q.status AS queue_status, q.is_eligible,
       q.game_type AS expected_game_type, q.payload_sha256 AS checkpoint_hash,
       g.game_pk AS canonical_pk, g.game_type AS canonical_game_type,
       g.payload_sha256 AS current_hash, f.relative_path, f.size_bytes,
       plays.play_count, pitches.*,
       CASE WHEN EXISTS (SELECT 1 FROM raw.GameLoad l WHERE l.game_pk=q.game_pk
                         AND l.payload_sha256=q.payload_sha256)
            THEN 1 ELSE 0 END AS checkpoint_load_exists,
       CASE WHEN EXISTS (SELECT 1 FROM raw.GameLoad l WHERE l.game_pk=g.game_pk
                         AND l.payload_sha256=g.payload_sha256
                         AND l.play_count=plays.play_count AND l.pitch_count=pitches.pitch_count)
            THEN 1 ELSE 0 END AS current_load_counts_match,
       b.game_pk AS boxscore_pk, b.team_count,b.player_count,b.venue_count,
       b.batter_count,b.pitcher_count,
       {BOX_SELECT},
       (SELECT COUNT_BIG(*) FROM baseball.TeamBoxscore x
        WHERE x.game_pk=g.game_pk AND x.payload_sha256=g.payload_sha256
          AND ((x.side='home' AND x.team_id=g.home_team_id AND x.bat_runs=g.home_runs
                AND (x.pitch_runs IS NULL OR x.pitch_runs=g.away_runs))
            OR (x.side='away' AND x.team_id=g.away_team_id AND x.bat_runs=g.away_runs
                AND (x.pitch_runs IS NULL OR x.pitch_runs=g.home_runs)))) AS matching_team_scores
FROM raw.BackfillGame q
LEFT JOIN baseball.Game g ON g.game_pk=q.game_pk
LEFT JOIN raw.GameFeed f ON g.game_pk=f.game_pk AND g.payload_sha256=f.payload_sha256
LEFT JOIN baseball.GameBoxscoreRevision b
    ON g.game_pk=b.game_pk AND g.payload_sha256=b.payload_sha256
OUTER APPLY (SELECT COUNT_BIG(*) AS play_count FROM baseball.Play p
             WHERE p.game_pk=g.game_pk) plays
OUTER APPLY (SELECT COUNT_BIG(*) AS pitch_count, {MEASURE_SELECT}
             FROM baseball.Pitch p WHERE p.game_pk=g.game_pk) pitches
WHERE q.job_name=?
ORDER BY q.game_pk
"""


def archive_issue(root: Path, row: dict, verify_hashes: bool) -> str | None:
    if not row["relative_path"] or not row["size_bytes"] or not row["current_hash"]:
        return "archive_manifest_missing"
    try:
        path = (root / row["relative_path"]).resolve()
        if not path.is_relative_to(root):
            return "archive_path_outside_root"
        if not path.is_file():
            return "archive_file_missing"
        if path.stat().st_size != row["size_bytes"]:
            return "archive_size_mismatch"
        if verify_hashes and not backfill.file_matches(root, row["relative_path"], row["current_hash"].strip()):
            return "archive_hash_mismatch_or_unreadable"
    except (OSError, RuntimeError, ValueError):
        return "archive_unreadable"
    return None


def summarize(rows: list[dict], root: Path, *, verify_hashes=False, sample_limit=20) -> dict:
    if not 1 <= sample_limit <= 100:
        raise ValueError("Sample limit must be 1–100")
    root = root.resolve()
    counters = Counter()
    issue_counts = Counter()
    samples = defaultdict(list)
    affected = {"error": set(), "incomplete": set(), "warning": set()}
    measure_counts = dict.fromkeys(MEASURES, 0)

    def issue(severity: str, code: str, gid: int):
        key = (severity, code)
        issue_counts[key] += 1
        affected[severity].add(gid)
        if len(samples[key]) < sample_limit:
            samples[key].append(gid)

    for row in rows:
        gid, status = row["game_pk"], row["queue_status"]
        counters["discovered"] += 1
        if not row["is_eligible"]:
            counters["excluded"] += 1
            issue("warning", "excluded_schedule_entry_review", gid)
            continue
        counters["eligible"] += 1
        counters[status] += 1
        if status == "pending":
            issue("incomplete", "pending_checkpoint", gid)
        elif status == "failed":
            issue("error", "failed_checkpoint", gid)
        elif status in {"loaded", "skipped"}:
            if not row["checkpoint_hash"] or not row["checkpoint_load_exists"]:
                issue("error", "checkpoint_without_successful_load", gid)
        else:
            issue("error", "invalid_checkpoint_status", gid)

        if row["canonical_pk"] is None:
            if status in {"loaded", "skipped"}:
                issue("error", "completed_checkpoint_missing_game", gid)
            else:
                issue("incomplete", "canonical_game_missing", gid)
            continue

        counters["canonical_games"] += 1
        counters["plays"] += row["play_count"]
        counters["pitches"] += row["pitch_count"]
        for m in MEASURES:
            measure_counts[m] += row[f"{m}_present"]
        if row["canonical_game_type"] != row["expected_game_type"]:
            issue("error", "canonical_game_type_mismatch", gid)
        if not row["play_count"] or not row["pitch_count"]:
            issue("error", "empty_play_or_pitch_facts", gid)
        if not row["current_load_counts_match"]:
            issue("error", "current_load_count_mismatch", gid)
        if (row["checkpoint_hash"] and row["current_hash"] and
                row["checkpoint_hash"].strip() != row["current_hash"].strip()):
            counters["checkpoint_revision_changed"] += 1

        problem = archive_issue(root, row, verify_hashes)
        if problem:
            issue("error", problem, gid)
        else:
            counters["archive_files_verified"] += 1

        if row["boxscore_pk"] is None:
            issue("incomplete", "current_boxscore_missing", gid)
            continue
        counters["current_boxscores"] += 1
        for table, expected in BOXCOUNTS:
            if row[f"{table}_count"] != row[expected]:
                issue("error", f"{table}_count_mismatch", gid)
        if row["matching_team_scores"] != 2:
            issue("error", "team_boxscore_score_mismatch", gid)

    total_pitches = counters["pitches"]
    outcome = ("error" if affected["error"] else
               "incomplete" if affected["incomplete"] or not counters["eligible"]
               else "queue_reconciled")
    columns = ("discovered", "eligible", "excluded", "pending", "loaded", "skipped",
               "failed", "canonical_games", "current_boxscores", "archive_files_verified",
               "checkpoint_revision_changed", "plays", "pitches")
    return {
        "status": outcome,
        "counts": {c: counters[c] for c in columns},
        "archive_verification": "size_and_sha256" if verify_hashes else "size_only",
        "affected_games": {k: len(v) for k,v in affected.items()},
        "issues": [{"severity": severity, "code": code, "count": count,
                    "sample_game_pks": samples[(severity,code)]}
                   for (severity,code),count in sorted(issue_counts.items())],
        "pitch_measurements": {m: {"present": n, "missing": total_pitches - n,
                                    "present_fraction": round(n/total_pitches, 6) if total_pitches else None}
                               for m,n in measure_counts.items()},
        "quality_scope": "persisted job and current warehouse; no independent source comparison",
    }


def audit(name: str, root: Path, *, verify_hashes=False, sample_limit=20) -> dict:
    name = backfill.job_name(name)
    with closing(db.connect()) as conn:
        c = conn.cursor()
        # Read a consistent SQL snapshot of the job and its facts. Do not hold
        # database locks while verifying files. Run with ingestion paused.
        c.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;")
        scope = c.execute("SELECT start_date,end_date,game_type FROM raw.BackfillJob WHERE job_name=?", name).fetchone()
        if scope is None:
            raise db.DatabaseError(f"Unknown backfill job: {name}")
        c.execute(AUDIT_SQL, name)
        columns = [d[0] for d in c.description]
        rows = [dict(zip(columns, row)) for row in c.fetchall()]
        conn.commit()
    result = summarize(rows, root, verify_hashes=verify_hashes, sample_limit=sample_limit)
    return {"job_name": name, "start_date": scope[0].isoformat(), "end_date": scope[1].isoformat(),
            "game_type": scope[2], **result}


def exit_code(result: dict) -> int:
    return {"queue_reconciled": 0, "error": 1, "incomplete": 2}[result["status"]]
