"""Bounded, resumable historical ingestion with SQL Server checkpoints."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

from . import db
from .normalize import is_final, object_at


LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScheduleGame:
    game_pk: int
    schedule_date: date
    game_type: str
    source_status: str
    eligible: bool


def job_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
        raise ValueError("Job name must be 1–64 letters, digits, dots, underscores or hyphens")
    return value.lower()


def resolve_final_duplicates(api, candidates: set[ScheduleGame]) -> ScheduleGame:
    """Reconcile conflicting final schedule appearances against a final game feed.

    A resumed/rescheduled game can appear on more than one schedule date.
    Its stable gamePk, not its schedule bucket, identifies the game. Keep one
    actually observed schedule entry; the canonical loader separately records
    gameData.datetime.officialDate, which can be outside the discovery window.
    """
    ordered = sorted(candidates, key=lambda g: (g.schedule_date, g.source_status))
    if len(ordered) == 1:
        return ordered[0]
    first = ordered[0]
    gid = first.game_pk
    try:
        feed = json.loads(api.game_feed(gid))
        if not isinstance(feed, dict):
            raise ValueError("Expected game feed object")
        gd = object_at(feed, "gameData")
        game = object_at(gd, "game")
        feed_pk = feed.get("gamePk", game.get("pk"))
        if type(feed_pk) is not int or feed_pk != gid or game.get("pk", gid) != gid:
            raise ValueError("gamePk mismatch")
        if game.get("type") != first.game_type:
            raise ValueError("game type mismatch")
        status = object_at(gd, "status")
        if not is_final(status):
            raise ValueError("game feed is not final")
        official = date.fromisoformat(object_at(gd, "datetime")["officialDate"])
        detail = status["detailedState"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Unable to reconcile conflicting final schedule entries for game {gid}: {exc}") from exc
    # Prefer an observed official-date bucket. If the original date is absent
    # (e.g. a narrow resumption-date job), keep the earliest observed bucket.
    # Where multiple details exist on the chosen date, prefer the feed detail.
    chosen = min(ordered, key=lambda g: (g.schedule_date != official, g.schedule_date,
                                          g.source_status != detail, g.source_status))
    LOG.warning("Resolved conflicting final schedule entries for game %s: observed=%s; "
                "feed official date=%s; selected schedule date=%s",
                gid, ", ".join(f"{g.schedule_date}:{g.source_status}" for g in ordered),
                official, chosen.schedule_date)
    return chosen


def discover(api, start: date, end: date, game_type: str,
             *, chunk_days: int = 14) -> list[ScheduleGame]:
    """Gather an immutable discovery snapshot, including excluded games.

    Fetch each small date chunk before persisting a job. Finality is recorded
    rather than silently dropping non-final games. Duplicate schedule entries
    for the same game prefer the final observation; conflicting finals are
    reconciled against a verified final game header before queue creation.
    """
    if end < start or chunk_days < 1 or chunk_days > 31:
        raise ValueError("Invalid date range or discovery chunk size")
    # Keep a single job ≤ 1 season/year; use separate named jobs for each season.
    if (end - start).days > 366:
        raise ValueError("A backfill job may span at most 367 days")
    if not re.fullmatch(r"[A-Z]{1,2}", game_type):
        raise ValueError("Provide one explicit MLB game type, e.g. R")
    games: dict[int, ScheduleGame] = {}
    final_observations: dict[int, set[ScheduleGame]] = {}
    day = start
    while day <= end:
        last = min(end, day + timedelta(days=chunk_days - 1))
        schedule = api.schedule(day, last)
        dates = schedule.get("dates")
        if not isinstance(dates, list):
            raise ValueError("Schedule response lacks dates array")
        raw_count = 0
        for entry in dates:
            if not isinstance(entry, dict) or not isinstance(entry.get("games"), list):
                raise ValueError("Invalid schedule date entry")
            schedule_date = date.fromisoformat(entry["date"])
            if not day <= schedule_date <= last:
                raise ValueError("Schedule response includes date outside requested chunk")
            raw_count += len(entry["games"])
            for game in entry["games"]:
                if not isinstance(game, dict):
                    raise ValueError("Non-object in MLB games array")
                source_type = game.get("gameType")
                if not isinstance(source_type, str):
                    raise ValueError("Schedule game lacks gameType")
                if source_type != game_type:
                    continue
                gid = game.get("gamePk")
                status = game.get("status")
                if type(gid) is not int or gid < 1 or not isinstance(status, dict):
                    raise ValueError("Schedule game lacks valid gamePk/status")
                detail = status.get("detailedState")
                if not isinstance(detail, str) or not detail or len(detail) > 128:
                    raise ValueError(f"Missing/invalid detailed state for {gid}")
                candidate = ScheduleGame(gid, schedule_date, source_type, detail, is_final(status))
                if candidate.eligible:
                    final_observations.setdefault(gid, set()).add(candidate)
                old = games.get(gid)
                if old is None or (candidate.eligible and not old.eligible):
                    games[gid] = candidate
                elif not old.eligible and not candidate.eligible and candidate.schedule_date >= old.schedule_date:
                    games[gid] = candidate
        total = schedule.get("totalGames")
        if total is not None and (type(total) is not int or total != raw_count):
            raise ValueError(f"Schedule count mismatch for {day} through {last}: {total!r} != {raw_count}")
        day = last + timedelta(days=1)
    # Reconcile after validating all raw chunk counts; identical final entries
    # require no extra fetch. Distinct gamePks (e.g. doubleheaders) stay distinct.
    for gid, candidates in sorted(final_observations.items()):
        if len(candidates) > 1:
            games[gid] = resolve_final_duplicates(api, candidates)
    return sorted(games.values(), key=lambda g: (g.schedule_date, g.game_pk))


PROGRESS_COLUMNS = (
    "job_name", "start_date", "end_date", "game_type", "discovered_at_utc",
    "discovered", "eligible", "pending", "loaded", "skipped", "failed", "excluded",
)


def _progress(cursor, name: str) -> dict:
    row = cursor.execute(
        "SELECT " + ",".join(f"[{c}]" for c in PROGRESS_COLUMNS)
        + " FROM [raw].[BackfillProgress] WHERE job_name=?", name
    ).fetchone()
    if row is None:
        raise db.DatabaseError(f"Unknown backfill job: {name}")
    result = dict(zip(PROGRESS_COLUMNS, row))
    for col in ("start_date", "end_date", "discovered_at_utc"):
        result[col] = result[col].isoformat()
    return result


def progress(name: str) -> dict:
    with closing(db.connect()) as conn:
        return _progress(conn.cursor(), job_name(name))


def plan(api, name: str, start: date, end: date, game_type: str) -> dict:
    name = job_name(name)
    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        try:
            db.lock(cursor, f"mlb-engine:backfill:{name}")
            previous = cursor.execute(
                "SELECT start_date,end_date,game_type FROM [raw].[BackfillJob] WHERE job_name=?", name
            ).fetchone()
            if previous:
                if tuple(previous) != (start, end, game_type):
                    raise db.DatabaseError("Job scope is immutable; choose a new job name for a different range/type")
                result = _progress(cursor, name)
                conn.commit()
                return result
            # Commit read transaction, session lock remains held. Do not hold
            # database write locks while waiting for MLB's schedule API.
            conn.commit()
            games = discover(api, start, end, game_type)
            cursor.execute("""
                INSERT INTO [raw].[BackfillJob] (job_name,start_date,end_date,game_type)
                VALUES (?,?,?,?)
            """, name, start, end, game_type)
            if games:
                cursor.executemany("""
                    INSERT INTO [raw].[BackfillGame]
                        (job_name,game_pk,schedule_date,game_type,source_status,is_eligible,status)
                    VALUES (?,?,?,?,?,?,?)
                """, [(name, g.game_pk, g.schedule_date, g.game_type,
                       g.source_status, g.eligible, "pending" if g.eligible else "excluded")
                      for g in games])
            result = _progress(cursor, name)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def safe_error(exc: Exception) -> str:
    if type(exc).__module__.startswith("pyodbc"):
        # Do not persist ODBC messages that could contain connection settings.
        return f"{type(exc).__name__}: ODBC operation failed"
    return f"{type(exc).__name__}: {exc}"[:1000]


def file_matches(root: Path, relative_path: str, sha256: str) -> bool:
    """An existing canonical feed can be skipped only if its archived bytes exist."""
    root = root.resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return False
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == sha256


class Checkpoints:
    """Single-job queue repository; caller holds a session application lock."""

    def __init__(self, conn, name: str, raw_dir: Path):
        self.conn = conn
        self.name = name
        self.raw_dir = raw_dir
        self.cursor = conn.cursor()

    def candidates(self, limit: int, retry_failed: bool, failed_only: bool = False) -> list[tuple[int, str]]:
        predicate = ("status='failed'" if failed_only else
                     "status IN ('pending','failed')" if retry_failed else "status='pending'")
        # Limit is parameterized via TOP (?); the filter is an internal literal.
        rows = self.cursor.execute(
            f"""SELECT TOP (?) game_pk,game_type FROM [raw].[BackfillGame]
                WHERE job_name=? AND {predicate}
                ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, schedule_date,game_pk""",
            limit, self.name,
        ).fetchall()
        self.conn.commit()
        return [(int(row[0]), str(row[1])) for row in rows]

    def begin(self, gid: int):
        self.cursor.execute("""
            UPDATE [raw].[BackfillGame] SET attempt_count=attempt_count+1,
                last_attempt_utc=SYSUTCDATETIME()
            WHERE job_name=? AND game_pk=?
        """, self.name, gid)
        self.conn.commit()

    def existing_hash(self, gid: int, game_type: str) -> str | None:
        # Verify the current database revision has a successful load with the
        # same event counts and a matching content-addressed local raw file.
        row = self.cursor.execute("""
            SELECT v.payload_sha256,f.relative_path
            FROM [baseball].[GameValidation] v
            JOIN [raw].[GameFeed] f
              ON v.game_pk=f.game_pk AND v.payload_sha256=f.payload_sha256
            WHERE v.game_pk=? AND v.game_type=? AND v.play_count>0 AND v.pitch_count>0
              AND EXISTS (
                SELECT 1 FROM [raw].[GameLoad] l
                WHERE l.game_pk=v.game_pk AND l.payload_sha256=v.payload_sha256
                  AND l.play_count=v.play_count AND l.pitch_count=v.pitch_count
              )
        """, gid, game_type).fetchone()
        self.conn.commit()
        if row:
            digest = row[0].strip()
            if file_matches(self.raw_dir, row[1], digest):
                return digest
        return None

    def complete(self, gid: int, status: str, disposition: str, sha: str):
        self.cursor.execute("""
            UPDATE [raw].[BackfillGame]
            SET status=?, disposition=?, payload_sha256=?, completed_at_utc=SYSUTCDATETIME(),
                last_error=NULL
            WHERE job_name=? AND game_pk=?
        """, status, disposition, sha, self.name, gid)
        self.conn.commit()

    def failed(self, gid: int, msg: str):
        self.conn.rollback()
        self.cursor.execute("""
            UPDATE [raw].[BackfillGame] SET status='failed', last_error=?,
                disposition=NULL, payload_sha256=NULL, completed_at_utc=NULL
            WHERE job_name=? AND game_pk=?
        """, msg, self.name, gid)
        self.conn.commit()


def process_batch(checkpoints, candidates: list[tuple[int, str]], load: Callable,
                  *, emit: Callable, refresh_existing: bool = False):
    """Process a bounded group; checkpoint only after a successful warehouse
    transaction. Interruptions propagate (do not mark an interrupt as failure).
    An interrupted post-commit load will be recognized as existing on rerun.
    """
    for gid, game_type in candidates:
        checkpoints.begin(gid)
        try:
            existing = None if refresh_existing else checkpoints.existing_hash(gid, game_type)
            if existing is not None:
                checkpoints.complete(gid, "skipped", "already_loaded", existing)
                result = {"game_pk": gid, "disposition": "already_loaded", "sha256": existing}
            else:
                result = load(gid, game_type)
                # The callback must report a committed real load, never validate-only.
                if result["disposition"] not in {"inserted", "replaced", "unchanged"}:
                    raise db.DatabaseError("Backfill received a non-committed load disposition")
                checkpoints.complete(gid, "loaded", result["disposition"], result["sha256"])
        except Exception as exc:
            msg = safe_error(exc)
            checkpoints.failed(gid, msg)
            result = {"game_pk": gid, "disposition": "failed", "error": msg}
        # Broken stdout must not rewrite a successful durable checkpoint.
        emit(result)


def run(name: str, raw_dir: Path, load: Callable, *, limit: int = 100,
        retry_failed: bool = False, failed_only: bool = False, refresh_existing: bool = False,
        emit: Callable = lambda data: print(json.dumps(data), flush=True)) -> dict:
    if not 1 <= limit <= 2500:
        raise ValueError("Batch limit must be between 1 and 2500")
    if retry_failed and failed_only:
        raise ValueError("Choose either retry_failed or failed_only")
    name = job_name(name)
    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        try:
            db.lock(cursor, f"mlb-engine:backfill:{name}")
            _progress(cursor, name)  # refuse unknown jobs before work
            conn.commit()
            checkpoints = Checkpoints(conn, name, raw_dir)
            candidates = checkpoints.candidates(limit, retry_failed, failed_only)
            process_batch(checkpoints, candidates, load, emit=emit,
                          refresh_existing=refresh_existing)
            summary = _progress(cursor, name)
            conn.commit()
            return summary
        except BaseException:
            conn.rollback()
            raise


def failures(name: str, *, limit: int = 100) -> list[dict]:
    name = job_name(name)
    if not 1 <= limit <= 2500:
        raise ValueError("Failure list limit must be between 1 and 2500")
    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        _progress(cursor, name)
        rows = cursor.execute("""
            SELECT TOP (?) game_pk,schedule_date,attempt_count,last_error
            FROM [raw].[BackfillGame] WHERE job_name=? AND status='failed'
            ORDER BY schedule_date,game_pk
        """, limit, name).fetchall()
        return [{"game_pk": r[0], "schedule_date": r[1].isoformat(),
                 "attempt_count": r[2], "last_error": r[3]} for r in rows]
