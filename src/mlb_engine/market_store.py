"""Transactional SQL Server staging of archived provider moneyline observations."""
from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timezone

from . import db
from .market_import import EVENT_COLUMNS, QUOTE_COLUMNS, SPEC

KEY_COLUMNS = ("provider", "source_sha256")
IMPORT_COLUMNS = KEY_COLUMNS + ("relative_path", "size_bytes", "parser_spec", "imported_at_utc",
                                "event_count", "quote_count", "rejection_count", "summary_json")


def sql_value(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def insert_rows(cursor, table, columns, key, rows):
    sql = db.insert_sql(table, KEY_COLUMNS + columns)
    for offset in range(0, len(rows), 1000):
        args = [key + tuple(sql_value(v) for v in db.values(row, columns))
                for row in rows[offset:offset + 1000]]
        if args:
            cursor.executemany(sql, args)


def persisted_counts(cursor, key):
    return tuple(cursor.execute(f"SELECT COUNT_BIG(*) FROM [market].[{table}] "
                                "WHERE provider=? AND source_sha256=?", *key).fetchone()[0]
                 for table in ("SourceEvent", "SourceMoneyline"))


def load(report, batch, *, imported_at):
    key = (report["provider"], report["source_sha256"])
    expected = (len(batch.events), len(batch.quotes))
    if batch.provider != key[0] or report["spec"] != SPEC or expected != (report["events"], report["paired_quotes"]):
        raise db.DatabaseError("Source import metadata does not match normalized batch")
    if not expected[0] or not expected[1]:
        raise db.DatabaseError("No paired observations to stage")
    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SET XACT_ABORT ON; SET NOCOUNT ON;")
            db.lock(cursor, f"mlb-engine:market:{key[0]}:{key[1]}")
            old = cursor.execute("""
                SELECT parser_spec, event_count, quote_count, rejection_count, size_bytes
                FROM [market].[SourceImport] WHERE provider=? AND source_sha256=?
            """, *key).fetchone()
            if old:
                if tuple(old) != (SPEC, *expected, len(batch.rejects), report["size_bytes"]) or persisted_counts(cursor, key) != expected:
                    raise db.DatabaseError("Existing source import failed count/spec reconciliation")
                conn.commit()
                return "unchanged"
            cursor.execute(db.insert_sql("[market].[SourceImport]", IMPORT_COLUMNS),
                           *(key + (report["relative_path"], report["size_bytes"], SPEC, sql_value(imported_at),
                                    *expected, len(batch.rejects), json.dumps(report, sort_keys=True))))
            insert_rows(cursor, "[market].[SourceEvent]", EVENT_COLUMNS, key, batch.events)
            insert_rows(cursor, "[market].[SourceMoneyline]", QUOTE_COLUMNS, key, batch.quotes)
            if persisted_counts(cursor, key) != expected:
                raise db.DatabaseError("Source import failed count reconciliation")
            conn.commit()
            return "inserted"
        except BaseException:
            conn.rollback()
            raise
