"""Manual ingestion commands, offline replay and date-based discovery."""

from __future__ import annotations

import argparse
import json
import logging
import os


from datetime import date
from pathlib import Path

from . import backfill, boxscore_store, db, quality
from .api import StatsApi
from .normalize import is_final, normalize
from .raw import SnapshotStore, utc_now

LOG = logging.getLogger("mlb_engine")


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("Must be positive")
    return number


def ingest(game_pk: int, payload: bytes, store: SnapshotStore,
           source: str, *, validate_only: bool = False, expected_game_type: str | None = None) -> dict:
    snapshot = store.put(game_pk, payload, source=source, observed_at=utc_now())
    normalized = normalize(payload, expected_game_pk=game_pk)
    if expected_game_type is not None and normalized.game["game_type"] != expected_game_type:
        raise ValueError(f"Game {game_pk} source type differs from requested type {expected_game_type}")
    result = {
        "game_pk": game_pk, "game_type": normalized.game["game_type"],
        "official_date": normalized.game["official_date"].isoformat(),
        "home_runs": normalized.game["home_runs"], "away_runs": normalized.game["away_runs"],
        "plays": len(normalized.plays), "pitches": len(normalized.pitches),
        "sha256": snapshot.sha256, "raw_path": snapshot.relative_path,
    }
    if validate_only:
        result["disposition"] = "validated"
    else:
        result["disposition"] = db.load_game(snapshot, normalized).disposition
    return result


def schedule_ids(schedule: dict, *, game_type: str | None) -> list[int]:
    dates = schedule.get("dates")
    if not isinstance(dates, list):
        raise ValueError("Schedule response has no dates array")
    ids = set()
    for day in dates:
        games = day.get("games")
        if not isinstance(games, list):
            raise ValueError("Schedule date has no games array")
        for game in games:
            if not is_final(game.get("status", {})):
                continue
            if game_type is not None and game.get("gameType") != game_type:
                continue
            gid = game.get("gamePk")
            if type(gid) is not int or gid < 1:
                raise ValueError("Final scheduled game has invalid gamePk")
            ids.add(gid)
    return sorted(ids)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mlb-engine", description=__doc__)
    p.add_argument("--raw-dir", type=Path, default=Path(os.getenv("MLB_RAW_DIR", "data/raw")))
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Apply pending migrations to the configured database")
    from .market_import import PROVIDERS
    market = sub.add_parser("import-free-odds", help="Archive and validate a local odds JSON file; no network calls")
    market.add_argument("--provider", choices=PROVIDERS, required=True)
    market.add_argument("--file", type=Path, required=True)
    market.add_argument("--archive-dir", type=Path, default=Path("data/odds/archive"))
    market.add_argument("--confirm-data-rights", action="store_true", required=True,
                        help="Confirm permission to store and use the supplied data locally")
    market.add_argument("--load-sql", action="store_true", help="Explicitly stage accepted rows in SQL Server")
    catalog = sub.add_parser("export-market-games", help="Export verified development-season game identities (read-only SQL; pause ingestion first)")
    catalog.add_argument("--season", type=positive_int, required=True)
    catalog.add_argument("--output-dir", type=Path, required=True)
    match = sub.add_parser("match-free-odds", help="Match archived odds events to verified local game catalogs; no SQL or network")
    match.add_argument("--import-dir", type=Path, required=True, action="append",
                       help="Path to an imported free_moneyline_v1 directory (repeatable)")
    match.add_argument("--catalog-dir", type=Path, required=True, action="append",
                       help="Path to an exported game catalog (repeatable)")
    match.add_argument("--output-dir", type=Path, required=True)
    match.add_argument("--confirm-data-rights", required=True, action="store_true")
    smoke = sub.add_parser("smoke-match-odds", help="Exercise identity matching with fictional data; no SQL or network")
    smoke.add_argument("--output-dir", type=Path, required=True)
    game = sub.add_parser("ingest-game", help="Fetch, archive, validate, and load one final game")
    game.add_argument("game_pk", type=positive_int)
    game.add_argument("--validate-only", action="store_true", help="Do not connect to SQL Server")
    replay = sub.add_parser("replay-game", help="Read a previously saved feed instead of calling the API")
    replay.add_argument("game_pk", type=positive_int)
    replay.add_argument("file", type=Path)
    replay.add_argument("--validate-only", action="store_true")
    day = sub.add_parser("ingest-range", help="Discover and ingest completed games for an inclusive date range")
    day.add_argument("--start", type=date.fromisoformat, required=True)
    day.add_argument("--end", type=date.fromisoformat, required=True)
    day.add_argument("--game-type", default="R", help="R (regular season) by default, or ALL")
    day.add_argument("--validate-only", action="store_true")
    plan = sub.add_parser("plan-backfill", help="Discover and persist a season-size game queue")
    plan.add_argument("--job", required=True)
    plan.add_argument("--start", type=date.fromisoformat, required=True)
    plan.add_argument("--end", type=date.fromisoformat, required=True)
    plan.add_argument("--game-type", default="R")
    run = sub.add_parser("run-backfill", help="Process a bounded batch and persist checkpoints")
    run.add_argument("--job", required=True)
    run.add_argument("--limit", type=positive_int, default=100)
    retry = run.add_mutually_exclusive_group()
    retry.add_argument("--retry-failed", action="store_true", help="Include failed games along with pending games")
    retry.add_argument("--failed-only", action="store_true", help="Retry only failed checkpoints")
    run.add_argument("--refresh-existing", action="store_true", help="Refetch existing games in this batch")
    status = sub.add_parser("backfill-status", help="Show persisted queue progress")
    status.add_argument("--job", required=True)
    status.add_argument("--failures", action="store_true", help="Include up to 100 failed games")
    boxscore = sub.add_parser("materialize-boxscores", help="Build official boxscore facts from archived game feeds")
    choice = boxscore.add_mutually_exclusive_group()
    choice.add_argument("--game-pk", type=positive_int)
    choice.add_argument("--season", type=positive_int)
    boxscore.add_argument("--limit", type=positive_int, default=100)
    sub.add_parser("boxscore-status", help="Show current boxscore coverage by season and game type")
    audit = sub.add_parser("audit-backfill", help="Reconcile a persisted job with warehouse facts and archive files")
    audit.add_argument("--job", required=True)
    audit.add_argument("--verify-hashes", action="store_true", help="Verify current archive SHA-256 as well as size")
    audit.add_argument("--sample-limit", type=positive_int, default=20, help="Maximum game IDs per issue (1–100)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    store = SnapshotStore(args.raw_dir)
    api = StatsApi()
    try:
        if args.command == "init-db":
            print(json.dumps({"applied_migrations": db.init_db()}))
        elif args.command == "import-free-odds":
            from . import market_import
            result = market_import.run(args.provider, args.file, args.archive_dir, load_sql=args.load_sql)
            print(json.dumps(result, indent=2))
            return 0 if result["paired_quotes"] else 1
        elif args.command == "export-market-games":
            from . import market_match
            print(json.dumps(market_match.export_catalog(args.season, store.root, args.output_dir), indent=2))
        elif args.command == "match-free-odds":
            from . import market_match
            result = market_match.match(args.import_dir, args.catalog_dir, args.output_dir)
            print(json.dumps(result, indent=2))
            return 0 if result["matched_events"] else 1
        elif args.command == "smoke-match-odds":
            from . import market_match
            result = market_match.smoke(args.output_dir)
            print(json.dumps(result, indent=2))
            return 0 if result["matched_events"] == 1 and result["synthetic_only"] else 1
        elif args.command == "ingest-game":
            print(json.dumps(ingest(args.game_pk, api.game_feed(args.game_pk), store,
                                    "mlb_api", validate_only=args.validate_only)))
        elif args.command == "replay-game":
            print(json.dumps(ingest(args.game_pk, args.file.read_bytes(), store,
                                    "file_replay", validate_only=args.validate_only)))
        elif args.command == "plan-backfill":
            print(json.dumps(backfill.plan(api, args.job, args.start, args.end, args.game_type.upper())))
        elif args.command == "run-backfill":
            summary = backfill.run(
                args.job, store.root,
                lambda gid, gt: ingest(gid, api.game_feed(gid), store, "mlb_api", expected_game_type=gt),
                limit=args.limit, retry_failed=args.retry_failed, failed_only=args.failed_only,
                refresh_existing=args.refresh_existing,
            )
            print(json.dumps(summary))
            return 1 if summary["failed"] else 0
        elif args.command == "backfill-status":
            summary = backfill.progress(args.job)
            if args.failures:
                summary["failed_games"] = backfill.failures(args.job)
            print(json.dumps(summary))
        elif args.command == "materialize-boxscores":
            summary = boxscore_store.materialize_batch(store.root, limit=args.limit,
                                                        season=args.season, game_pk=args.game_pk)
            print(json.dumps(summary))
            return 1 if summary["failed"] else 0
        elif args.command == "boxscore-status":
            print(json.dumps(boxscore_store.coverage()))
        elif args.command == "audit-backfill":
            result = quality.audit(args.job, store.root, verify_hashes=args.verify_hashes,
                                   sample_limit=args.sample_limit)
            print(json.dumps(result, indent=2))
            return quality.exit_code(result)
        elif args.command == "ingest-range":
            if args.end < args.start or (args.end - args.start).days > 366:
                raise ValueError("Use an inclusive date range of at most 367 days")
            ids = schedule_ids(api.schedule(args.start, args.end),
                               game_type=None if args.game_type.upper() == "ALL" else args.game_type.upper())
            failed = []
            for gid in ids:
                try:
                    print(json.dumps(ingest(gid, api.game_feed(gid), store, "mlb_api",
                                            validate_only=args.validate_only)), flush=True)
                except Exception as exc:
                    # Do not accidentally log an ODBC connection string.
                    LOG.error("game_pk=%s failed (%s): %s", gid, type(exc).__name__,
                              str(exc) if not type(exc).__module__.startswith("pyodbc") else "ODBC operation failed")
                    failed.append(gid)
            print(json.dumps({"discovered": len(ids), "failed_game_pks": failed}))
            return 1 if failed else 0
        return 0
    except Exception as exc:
        LOG.error("%s: %s", type(exc).__name__,
                  str(exc) if not type(exc).__module__.startswith("pyodbc") else "ODBC operation failed; check local SQL Server and connection settings")
        return 1
