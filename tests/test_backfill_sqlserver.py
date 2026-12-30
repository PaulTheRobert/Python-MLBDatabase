"""Opt-in SQL Server queue integration; disposable *_test database only."""
import json
import os
import tempfile
import unittest
import uuid
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import Mock

from mlb_engine import backfill, db
from mlb_engine.cli import ingest
from mlb_engine.raw import SnapshotStore
from test_foundation import PAYLOAD, GAME_PK

DAY = date(2026, 7, 14)
TEST_GAME = GAME_PK + 1


@unittest.skipUnless(os.getenv("MLB_RUN_SQL_INTEGRATION") == "1",
                     "Set MLB_RUN_SQL_INTEGRATION=1 with a disposable *_test database")
class BackfillSqlServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with closing(db.connect()) as conn:
            name = conn.cursor().execute("SELECT DB_NAME()").fetchone()[0]
            if not name.lower().endswith("_test"):
                raise RuntimeError("Integration requires a disposable *_test database")
        db.init_db()

    def test_plan_fail_retry_resume_skip(self):
        job = "test-" + uuid.uuid4().hex
        other_job = job + "-skip"
        fixture = json.loads(PAYLOAD)
        fixture["gamePk"] = TEST_GAME
        fixture["gameData"]["game"]["pk"] = TEST_GAME
        payload = json.dumps(fixture).encode()
        api = Mock()
        api.schedule.return_value = {"dates": [{"date": DAY.isoformat(), "games": [
            {"gamePk": TEST_GAME, "gameType": "R", "status": {"abstractGameState": "Final", "detailedState": "Final"}},
            {"gamePk": TEST_GAME+1, "gameType": "R", "status": {"abstractGameState": "Preview", "detailedState": "Postponed"}}
        ]}], "totalGames": 2}
        # Re-run safe cleanup of only the synthetic game used by this test suite.
        def cleanup():
            with closing(db.connect()) as conn:
                cursor = conn.cursor()
                for name in (job, other_job):
                    cursor.execute("DELETE FROM raw.BackfillGame WHERE job_name=?", name)
                    cursor.execute("DELETE FROM raw.BackfillJob WHERE job_name=?", name)
                for table in ("raw.GameLoad","baseball.Pitch","baseball.Play","baseball.Game","raw.GameFeed"):
                    cursor.execute(f"DELETE FROM {table} WHERE game_pk=?", TEST_GAME)
                conn.commit()
        cleanup()
        self.addCleanup(cleanup)
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp))
            planned = backfill.plan(api, job, DAY, DAY, "R")
            self.assertEqual((planned["pending"], planned["excluded"]), (1,1))
            self.assertEqual(backfill.plan(api, job, DAY, DAY, "R"), planned)
            api.schedule.assert_called_once()
            result = backfill.run(job, store.root, Mock(side_effect=ValueError("test failure")), emit=Mock())
            self.assertEqual(result["failed"], 1)
            self.assertEqual(backfill.failures(job)[0]["attempt_count"], 1)
            def load(gid, gt):
                return ingest(gid, payload, store, "file_replay", expected_game_type=gt)
            result = backfill.run(job, store.root, load, retry_failed=True, emit=Mock())
            self.assertEqual((result["loaded"],result["failed"],result["pending"]), (1,0,0))
            self.assertEqual(backfill.run(job, store.root, Mock(), emit=Mock()), result)
            backfill.plan(api, other_job, DAY, DAY, "R")
            loader = Mock()
            self.assertEqual(backfill.run(other_job, store.root, loader, emit=Mock())["skipped"], 1)
            loader.assert_not_called()
