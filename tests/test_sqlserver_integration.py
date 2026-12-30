"""Opt-in integration tests. Requires a dedicated disposable *_test database."""
import json
import os
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mlb_engine import db
from mlb_engine.normalize import normalize
from mlb_engine.raw import SnapshotStore
from test_foundation import PAYLOAD, GAME_PK


@unittest.skipUnless(os.getenv("MLB_RUN_SQL_INTEGRATION") == "1",
                     "Set MLB_RUN_SQL_INTEGRATION=1 with a disposable *_test database")
class SqlServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with closing(db.connect()) as conn:
            name = conn.cursor().execute("SELECT DB_NAME()").fetchone()[0]
            if not name.lower().endswith("_test"):
                raise RuntimeError("Integration requires a disposable database whose name ends in _test")
        db.init_db()

    def test_migrations_idempotent_and_load_replay(self):
        self.assertEqual(db.init_db(), [])
        # Tests use a dedicated disposable database. Delete prior synthetic
        # observations only, so a second integration run tests insertion again.
        with closing(db.connect()) as conn:
            c = conn.cursor()
            for table in ("[raw].[GameLoad]", "[baseball].[Pitch]", "[baseball].[Play]",
                          "[baseball].[Game]", "[raw].[GameFeed]"):
                c.execute(f"DELETE FROM {table} WHERE game_pk=?", GAME_PK)
            conn.commit()
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp))
            instant = datetime.now(timezone.utc)
            snap = store.put(GAME_PK, PAYLOAD, source="file_replay", observed_at=instant)
            rows = normalize(PAYLOAD, expected_game_pk=GAME_PK)
            self.assertEqual(db.load_game(snap, rows).disposition, "inserted")
            self.assertEqual(db.load_game(snap, rows).disposition, "unchanged")
            # A changed feed supplied via replay cannot silently overwrite current facts.
            changed_payload = PAYLOAD + b"\n"
            changed = store.put(GAME_PK, changed_payload, source="file_replay", observed_at=instant+timedelta(seconds=1))
            with self.assertRaises(db.DatabaseError):
                db.load_game(changed, rows)
            # Simulate a newer upstream correction that fails a SQL CHECK constraint.
            corrected = store.put(GAME_PK, changed_payload, source="mlb_api", observed_at=instant+timedelta(seconds=2))
            bad_rows = normalize(changed_payload, expected_game_pk=GAME_PK)
            bad_rows.pitches[0]["event_index"] = -1
            with self.assertRaises(Exception):
                db.load_game(corrected, bad_rows)
            with closing(db.connect()) as conn:
                row = conn.cursor().execute(
                    "SELECT payload_sha256,play_count,pitch_count,home_runs,away_runs "
                    "FROM [baseball].[GameValidation] WHERE game_pk=?", GAME_PK).fetchone()
                self.assertEqual(tuple(row), (snap.sha256, 2, 4, 1, 0))
            # Valid correction replaces the entire canonical hierarchy in one transaction.
            fixed_rows = normalize(changed_payload, expected_game_pk=GAME_PK)
            self.assertEqual(db.load_game(corrected, fixed_rows).disposition, "replaced")
            self.assertEqual(db.load_game(corrected, fixed_rows).disposition, "unchanged")
