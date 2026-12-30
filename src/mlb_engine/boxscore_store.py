"""Replay verified, locally archived final feeds into versioned SQL boxscores."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from pathlib import Path

from . import db
from .backfill import safe_error
from .boxscore import BAT_FIELDS, PITCH_FIELDS, Boxscore, GameContext, parse_boxscore

REV = ("game_pk", "payload_sha256")
PIT = (*PITCH_FIELDS, "outs_recorded")
TABLES = (
    ("TeamGameSnapshot", "teams", ("team_id","team_name","abbreviation","league_id","division_id")),
    ("VenueGameSnapshot", "venues", ("venue_id","venue_name","city","state","country")),
    ("PlayerGameSnapshot", "players", ("team_id","player_id","full_name","position_code","primary_position_code",
                                       "bat_side","pitch_hand","batting_order","pitcher_sequence")),
    ("TeamBoxscore", "team_stats", ("team_id","side",*(f"bat_{k}" for k in BAT_FIELDS),*(f"pitch_{k}" for k in PIT))),
    ("BatterBoxscore", "batters", ("team_id","player_id",*BAT_FIELDS)),
    ("PitcherBoxscore", "pitchers", ("team_id","player_id",*PIT)),
)


def read_verified(root: Path, relative_path: str, digest: str, size: int) -> bytes:
    root = root.resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise db.DatabaseError("Raw feed path escapes archive directory")
    data = path.read_bytes()
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise db.DatabaseError("Raw feed size or SHA-256 disagrees with archive manifest")
    return data


def row_values(game_pk: int, sha: str, box: Boxscore):
    for table, attr, columns in TABLES:
        dest = (f"[baseball].[{table}]", REV+columns)
        rows = [db.values({"game_pk":game_pk, "payload_sha256":sha, **row}, dest[1]) for row in getattr(box, attr)]
        yield dest, rows


def expected_counts(box: Boxscore) -> dict:
    return {"team_count":len(box.teams),"player_count":len(box.players),"venue_count":len(box.venues),
            "batter_count":len(box.batters),"pitcher_count":len(box.pitchers)}


def verify_db_counts(cursor, gid: int, sha: str, counts: dict):
    for table, count_key in (
        ("TeamGameSnapshot","team_count"),("TeamBoxscore","team_count"),
        ("PlayerGameSnapshot","player_count"),("VenueGameSnapshot","venue_count"),
        ("BatterBoxscore","batter_count"),("PitcherBoxscore","pitcher_count"),
    ):
        observed = cursor.execute(f"SELECT COUNT_BIG(*) FROM [baseball].[{table}] WHERE game_pk=? AND payload_sha256=?",
                                  gid, sha).fetchone()[0]
        if observed != counts[count_key]:
            raise db.DatabaseError(f"Boxscore count mismatch in {table}: {observed} != {counts[count_key]}")


def materialize_game(root: Path, gid: int) -> dict:
    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SET XACT_ABORT ON; SET NOCOUNT ON;")
            # Same lock resource as canonical-game ingestion so a correction
            # cannot occur between reading the current hash and committing.
            db.lock(cursor, f"mlb-engine:game:{gid}")
            row = cursor.execute("""
                SELECT g.home_team_id,g.away_team_id,g.home_runs,g.away_runs,g.venue_id,
                       g.payload_sha256,f.relative_path,f.size_bytes
                FROM [baseball].[Game] g
                JOIN [raw].[GameFeed] f
                  ON g.game_pk=f.game_pk AND g.payload_sha256=f.payload_sha256
                WHERE g.game_pk=?
            """, gid).fetchone()
            if row is None:
                raise db.DatabaseError(f"Unknown canonical game: {gid}")
            context = GameContext(gid, *tuple(row)[:5])
            digest, path, size = row[5].strip(), row[6], row[7]
            count_keys = ("team_count","player_count","venue_count","batter_count","pitcher_count")
            existing = cursor.execute("""
                SELECT team_count,player_count,venue_count,batter_count,pitcher_count
                FROM [baseball].[GameBoxscoreRevision] WHERE game_pk=? AND payload_sha256=?
            """, gid, digest).fetchone()
            if existing:
                counts = dict(zip(count_keys, existing))
                verify_db_counts(cursor, gid, digest, counts)
                conn.commit()
                return {"game_pk":gid,"sha256":digest,"disposition":"unchanged", **counts}

            payload = read_verified(root, path, digest, size)
            normalized = parse_boxscore(payload, context)
            counts = expected_counts(normalized)
            # Build/validate all parameter lists before making any fact writes.
            rows = list(row_values(gid, digest, normalized))
            cursor.execute(db.insert_sql("[baseball].[GameBoxscoreRevision]", REV+count_keys),
                           gid, digest, *(counts[k] for k in count_keys))
            for (table, columns), parameters in rows:
                if parameters:
                    cursor.executemany(db.insert_sql(table, columns), parameters)
            verify_db_counts(cursor, gid, digest, counts)
            conn.commit()
            return {"game_pk":gid,"sha256":digest,"disposition":"materialized", **counts}
        except BaseException:
            conn.rollback()
            raise


def pending_games(limit: int, season: int | None) -> list[int]:
    if not 1 <= limit <= 2500:
        raise ValueError("Boxscore batch limit must be 1–2500")
    with closing(db.connect()) as conn:
        predicate = " AND season=?" if season is not None else ""
        parameters = (limit, season) if season is not None else (limit,)
        rows = conn.cursor().execute(
            "SELECT TOP (?) game_pk FROM [baseball].[BoxscoreCoverage] WHERE materialized=0"
            + predicate + " ORDER BY official_date,game_pk", *parameters
        ).fetchall()
        return [r[0] for r in rows]


def materialize_batch(root: Path, *, limit: int = 100, season: int | None = None,
                      game_pk: int | None = None, emit=lambda r: print(json.dumps(r), flush=True)) -> dict:
    ids = [game_pk] if game_pk is not None else pending_games(limit, season)
    result = {"attempted":len(ids), "materialized":0,"unchanged":0,"failed":0,"failed_game_pks":[]}
    for gid in ids:
        try:
            row = materialize_game(root, gid)
            result[row["disposition"]] += 1
        except Exception as exc:
            row = {"game_pk":gid,"disposition":"failed","error":safe_error(exc)}
            result["failed"] += 1
            result["failed_game_pks"].append(gid)
        emit(row)
    return result


def coverage() -> list[dict]:
    with closing(db.connect()) as conn:
        result = conn.cursor().execute("""
            SELECT season,game_type,COUNT_BIG(*) AS games,
                   SUM(CAST(materialized AS bigint)) AS materialized,
                   SUM(1-CAST(materialized AS bigint)) AS pending
            FROM [baseball].[BoxscoreCoverage]
            GROUP BY season,game_type ORDER BY season,game_type
        """).fetchall()
        return [dict(zip(("season","game_type","games","materialized","pending"),row)) for row in result]
