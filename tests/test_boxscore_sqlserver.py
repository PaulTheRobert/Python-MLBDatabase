"""Opt-in real SQL Server test: revisions, replay and stale view exclusion."""
import os
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from datetime import date
from unittest.mock import Mock

from mlb_engine import db, backfill, quality, features
from mlb_engine.boxscore_store import materialize_game
from mlb_engine.cli import ingest
from mlb_engine.raw import SnapshotStore
from test_boxscore import TEST_GAME,payload,fixture


@unittest.skipUnless(os.getenv("MLB_RUN_SQL_INTEGRATION")=="1",
                     "Set MLB_RUN_SQL_INTEGRATION=1 with a disposable *_test database")
class BoxscoreSqlServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with closing(db.connect()) as conn:
            name=conn.cursor().execute("SELECT DB_NAME()").fetchone()[0]
            if not name.lower().endswith("_test"):
                raise RuntimeError("Integration requires a disposable *_test database")
        db.init_db()

    def test_materialize_repeat_and_correction(self):
        job = "quality-" + uuid.uuid4().hex
        def cleanup():
            with closing(db.connect()) as conn:
                cursor=conn.cursor()
                cursor.execute("DELETE FROM raw.BackfillGame WHERE job_name=?", job)
                cursor.execute("DELETE FROM raw.BackfillJob WHERE job_name=?", job)
                for table in ("baseball.BatterBoxscore","baseball.PitcherBoxscore","baseball.TeamBoxscore",
                              "baseball.PlayerGameSnapshot","baseball.TeamGameSnapshot","baseball.VenueGameSnapshot",
                              "baseball.GameBoxscoreRevision","raw.GameLoad","baseball.Pitch","baseball.Play",
                              "baseball.Game","raw.GameFeed"):
                    cursor.execute(f"DELETE FROM {table} WHERE game_pk=?",TEST_GAME)
                conn.commit()
        cleanup()
        self.addCleanup(cleanup)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);store=SnapshotStore(root)
            timed=fixture()
            for index, play in enumerate(timed["liveData"]["plays"]["allPlays"]):
                play["about"]["startTime"]=f"2026-07-15T0{2+index}:15:00Z"
                play["about"]["endTime"]=f"2026-07-15T0{2+index}:30:00Z"
            ingest(TEST_GAME,payload(timed),store,"mlb_api")
            api=Mock()
            day=date(2026,7,14)
            api.schedule.return_value={"dates":[{"date":day.isoformat(),"games":[
                {"gamePk":TEST_GAME,"gameType":"R","status":{"abstractGameState":"Final","detailedState":"Final"}}
            ]}],"totalGames":1}
            backfill.plan(api,job,day,day,"R")
            self.assertEqual(backfill.run(job,root,Mock(),emit=Mock())["skipped"],1)
            self.assertEqual(quality.audit(job,root)["status"],"incomplete")
            result=materialize_game(root,TEST_GAME)
            self.assertEqual(result["disposition"],"materialized")
            self.assertEqual(materialize_game(root,TEST_GAME)["disposition"],"unchanged")
            self.assertEqual(quality.audit(job,root,verify_hashes=True)["status"],"queue_reconciled")
            artifact=features.export(job,root,root/"feature-smoke",allow_incomplete=True)
            self.assertTrue(artifact["smoke_test_only"])
            self.assertEqual(artifact["counts"]["target_rows"],1)
            changed=timed
            changed["gameData"]["venue"]["name"]="Corrected fixture park"
            ingest(TEST_GAME,payload(changed),store,"mlb_api")
            with closing(db.connect()) as conn:
                c=conn.cursor()
                self.assertEqual(c.execute("SELECT COUNT(*) FROM baseball.BatterGameStats WHERE game_pk=?",TEST_GAME).fetchone()[0],0)
            self.assertEqual(quality.audit(job,root)["status"],"incomplete")
            materialize_game(root,TEST_GAME)
            audited=quality.audit(job,root,verify_hashes=True)
            self.assertEqual(audited["status"],"queue_reconciled")
            self.assertEqual(audited["counts"]["checkpoint_revision_changed"],1)
            with closing(db.connect()) as conn:
                c=conn.cursor()
                self.assertEqual(c.execute("SELECT COUNT(*) FROM baseball.BatterGameStats WHERE game_pk=?",TEST_GAME).fetchone()[0],2)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM baseball.GameBoxscoreRevision WHERE game_pk=?",TEST_GAME).fetchone()[0],2)
