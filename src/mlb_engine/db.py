"""SQL Server Developer warehouse. All writes are parameterized and transactional."""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import timezone
from importlib.resources import files

from .normalize import NormalizedGame
from .raw import Snapshot

ADMIN_TABLE = "[mlb_admin].[Migration]"
FORBIDDEN_DATABASES = {"master", "tempdb", "model", "msdb", "mlb"}


class DatabaseError(RuntimeError):
    pass


def connect():
    connection_string = os.environ.get("MLB_SQL_CONNECTION_STRING")
    if not connection_string:
        raise DatabaseError("Set MLB_SQL_CONNECTION_STRING to your dedicated SQL Server database.")
    try:
        import pyodbc
    except ImportError as exc:
        raise DatabaseError("Install the SQL Server extra: python -m pip install -e '.[sqlserver]'") from exc
    # Disable pooling so session-level application locks are released when
    # this connection closes. Driver credentials are never logged.
    pyodbc.pooling = False
    conn = pyodbc.connect(connection_string, autocommit=False, timeout=15)
    try:
        name = conn.cursor().execute("SELECT DB_NAME()").fetchone()[0]
        if name.casefold() in FORBIDDEN_DATABASES:
            raise DatabaseError("Choose a dedicated new database (e.g. MLB2027); system and legacy MLB databases are refused.")
        conn.commit()
        return conn
    except BaseException:
        conn.close()
        raise


def lock(cursor, resource: str):
    # Session-owned lock serializes concurrent ingestion of the same game and
    # concurrent schema upgrades without depending on MERGE behavior.
    result = cursor.execute("""
        SET NOCOUNT ON;
        DECLARE @result int;
        EXEC @result = sys.sp_getapplock @Resource=?, @LockMode='Exclusive',
            @LockOwner='Session', @LockTimeout=30000;
        SELECT @result;
    """, resource).fetchone()
    if not result or result[0] < 0:
        raise DatabaseError(f"Unable to acquire application lock: {resource}")


def split_batches(script: str) -> list[str]:
    return [batch.strip() for batch in re.split(r"(?im)^\s*GO\s*$", script) if batch.strip()]


def init_db() -> list[str]:
    applied = []
    with closing(connect()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SET XACT_ABORT ON; SET NOCOUNT ON;")
            lock(cursor, "mlb-engine:migrations")
            cursor.execute("IF SCHEMA_ID(N'mlb_admin') IS NULL EXEC(N'CREATE SCHEMA [mlb_admin]');")
            cursor.execute(f"""
                IF OBJECT_ID(N'{ADMIN_TABLE}', N'U') IS NULL
                CREATE TABLE {ADMIN_TABLE} (
                    [filename] nvarchar(128) NOT NULL PRIMARY KEY,
                    [sha256] char(64) NOT NULL,
                    [applied_at_utc] datetime2(6) NOT NULL DEFAULT SYSUTCDATETIME()
                );
            """)
            migrations = sorted((p for p in files("mlb_engine").joinpath("migrations").iterdir()
                                 if p.name.endswith(".sql")), key=lambda p: p.name)
            for path in migrations:
                data = path.read_bytes()
                # Git checkouts can change CRLF on Windows. Normalize newlines
                # before hashing so the same migration is recognized across OSes.
                code = data.decode("utf-8").replace("\r\n", "\n")
                digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
                old = cursor.execute(f"SELECT sha256 FROM {ADMIN_TABLE} WHERE filename=?", path.name).fetchone()
                if old:
                    if old[0].strip() != digest:
                        raise DatabaseError(f"Previously applied migration has changed: {path.name}")
                    continue
                for batch in split_batches(code):
                    cursor.execute(batch)
                cursor.execute(f"INSERT INTO {ADMIN_TABLE} (filename,sha256) VALUES (?,?)", path.name, digest)
                applied.append(path.name)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return applied


GAME_COLUMNS = (
    "game_pk", "season", "game_type", "official_date", "scheduled_start_utc", "status",
    "home_team_id", "away_team_id", "venue_id", "home_runs", "away_runs", "payload_sha256", "observed_at_utc",
)
PLAY_COLUMNS = (
    "game_pk", "at_bat_index", "inning", "half_inning", "pitcher_id", "batter_id",
    "pitch_hand", "bat_side", "start_utc", "end_utc", "is_complete", "is_scoring_play",
    "result_type", "event_type", "event_name", "rbi", "home_score", "away_score",
)
PITCH_COLUMNS = (
    "game_pk", "at_bat_index", "event_index", "source_play_id", "pitch_number",
    "start_utc", "end_utc", "pitch_type", "call_code", "is_ball", "is_strike", "is_in_play",
    "balls_after", "strikes_after", "outs_after", "zone", "start_speed", "end_speed",
    "strike_zone_top", "strike_zone_bottom", "plate_x", "plate_z", "pfx_x", "pfx_z",
    "x0", "y0", "z0", "vx0", "vy0", "vz0", "ax", "ay", "az", "spin_rate",
    "spin_direction", "break_angle", "break_length", "launch_speed", "launch_angle",
    "hit_distance", "trajectory",
)


def insert_sql(table: str, columns: tuple[str, ...]) -> str:
    # Only internal constant table and column names are used here.
    return f"INSERT INTO {table} ({','.join(f'[{column}]' for column in columns)}) VALUES ({','.join('?' for _ in columns)})"


def values(row: dict, columns: tuple[str, ...]) -> tuple:
    if set(row) != set(columns):
        raise DatabaseError(f"Normalized row does not match destination columns: {set(row).symmetric_difference(columns)}")
    return tuple(row[column] for column in columns)


@dataclass(frozen=True)
class LoadResult:
    game_pk: int
    disposition: str
    play_count: int
    pitch_count: int


def load_game(snapshot: Snapshot, normalized: NormalizedGame) -> LoadResult:
    gid = normalized.game["game_pk"]
    if gid != snapshot.game_pk:
        raise DatabaseError("Snapshot game id differs from normalized game")

    # Validate row schemas and all keys before opening a transaction.
    at = snapshot.observed_at.astimezone(timezone.utc).replace(tzinfo=None)
    game_row = {**normalized.game, "payload_sha256": snapshot.sha256, "observed_at_utc": at}
    game_values = values(game_row, GAME_COLUMNS)
    play_values = [values(row, PLAY_COLUMNS) for row in normalized.plays]
    pitch_values = [values(row, PITCH_COLUMNS) for row in normalized.pitches]
    play_count, pitch_count = len(play_values), len(pitch_values)

    with closing(connect()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SET XACT_ABORT ON; SET NOCOUNT ON;")
            lock(cursor, f"mlb-engine:game:{gid}")
            previous = cursor.execute("""
                SELECT payload_sha256, observed_at_utc FROM [baseball].[Game] WHERE game_pk=?
            """, gid).fetchone()
            if previous and previous[0].strip() != snapshot.sha256:
                if snapshot.source != "mlb_api":
                    raise DatabaseError("Replay differs from existing game; refusing to overwrite live canonical facts. Fetch the current API feed instead.")
                if at <= previous[1]:
                    raise DatabaseError("Older or simultaneous observation cannot overwrite a newer canonical game.")

            cursor.execute("""
                IF NOT EXISTS (SELECT 1 FROM [raw].[GameFeed] WHERE game_pk=? AND payload_sha256=?)
                INSERT INTO [raw].[GameFeed]
                    (game_pk,payload_sha256,relative_path,size_bytes,first_observed_at_utc,source)
                    VALUES (?,?,?,?,?,?)
            """, gid, snapshot.sha256, gid, snapshot.sha256, snapshot.relative_path,
                snapshot.size_bytes, at, snapshot.source)
            # A shared raw folder may contain an earlier observation of the same bytes.
            cursor.execute("""
                UPDATE [raw].[GameFeed] SET first_observed_at_utc=?, source=?
                WHERE game_pk=? AND payload_sha256=? AND first_observed_at_utc>?
            """, at, snapshot.source, gid, snapshot.sha256, at)

            if previous and previous[0].strip() == snapshot.sha256:
                disposition = "unchanged"
                cursor.execute("""
                    UPDATE [baseball].[Game] SET observed_at_utc=?
                    WHERE game_pk=? AND observed_at_utc<?
                """, at, gid, at)
            else:
                disposition = "replaced" if previous else "inserted"
                if previous:
                    cursor.execute("DELETE FROM [baseball].[Pitch] WHERE game_pk=?", gid)
                    cursor.execute("DELETE FROM [baseball].[Play] WHERE game_pk=?", gid)
                    set_clause = ",".join(f"[{c}]=?" for c in GAME_COLUMNS[1:])
                    cursor.execute(f"""
                        UPDATE [baseball].[Game] SET {set_clause}, loaded_at_utc=SYSUTCDATETIME()
                        WHERE game_pk=?
                    """, *game_values[1:], gid)
                else:
                    cursor.execute(insert_sql("[baseball].[Game]", GAME_COLUMNS), *game_values)
                cursor.executemany(insert_sql("[baseball].[Play]", PLAY_COLUMNS), play_values)
                cursor.executemany(insert_sql("[baseball].[Pitch]", PITCH_COLUMNS), pitch_values)

            observed = cursor.execute("""
                SELECT play_count,pitch_count,home_runs,away_runs
                FROM [baseball].[GameValidation] WHERE game_pk=?
            """, gid).fetchone()
            expected = (play_count, pitch_count, normalized.game["home_runs"], normalized.game["away_runs"])
            if not observed or tuple(observed) != expected:
                raise DatabaseError(f"Reconciliation failed for game {gid}: expected {expected}, got {observed}")
            cursor.execute("""
                INSERT INTO [raw].[GameLoad]
                    (game_pk,payload_sha256,observed_at_utc,disposition,play_count,pitch_count)
                VALUES (?,?,?,?,?,?)
            """, gid, snapshot.sha256, at, disposition, play_count, pitch_count)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return LoadResult(gid, disposition, play_count, pitch_count)
