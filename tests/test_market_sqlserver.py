"""Opt-in market staging integration test; synthetic sources in *_test only."""
import json
import os
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from mlb_engine import db, market_import
from test_market_import import PAYLOAD


@unittest.skipUnless(os.getenv("MLB_RUN_SQL_INTEGRATION") == "1",
                     "Set MLB_RUN_SQL_INTEGRATION=1 with a disposable *_test database")
class MarketSqlServerTests(unittest.TestCase):
    def test_migration_import_replay_and_timing_constraint(self):
        with closing(db.connect()) as conn:
            if not conn.cursor().execute("SELECT DB_NAME()").fetchone()[0].lower().endswith("_test"):
                raise RuntimeError("Integration requires a disposable *_test database")
        db.init_db()
        self.assertEqual(db.init_db(), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Use unique valid source bytes, so no destructive cleanup is needed.
            input_path = root / "synthetic.json"
            # Add unique identity as a field that does not affect the parser.
            data = json.loads(PAYLOAD)
            data["test_unique"] = uuid.uuid4().hex
            input_path.write_text(json.dumps(data), encoding="utf-8")
            first = market_import.run("fastballapi", input_path, root / "archive", load_sql=True)
            self.assertEqual(first["sql_disposition"], "inserted")
            self.assertEqual(market_import.run("fastballapi", input_path, root / "archive", load_sql=True)["sql_disposition"], "unchanged")
            key = first["source_sha256"]
            with closing(db.connect()) as conn:
                c = conn.cursor()
                try:
                    self.assertEqual(c.execute("SELECT COUNT(*) FROM [market].[SourceMoneyline] "
                                               "WHERE provider='fastballapi' AND source_sha256=? AND captured_utc IS NOT NULL",
                                               key).fetchone()[0], 2)
                    with self.assertRaises(Exception):
                        c.execute("UPDATE [market].[SourceMoneyline] SET captured_utc=NULL "
                                  "WHERE provider='fastballapi' AND source_sha256=?", key)
                    conn.rollback()
                finally:
                    # Clean up only this dedicated synthetic source in the disposable database.
                    conn.rollback()
                    for table in ("SourceMoneyline", "SourceEvent", "SourceImport"):
                        c.execute(f"DELETE FROM [market].[{table}] WHERE provider='fastballapi' AND source_sha256=?", key)
                    conn.commit()
