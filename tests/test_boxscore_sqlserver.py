"""Opt-in real SQL Server test: revisions, replay and stale view exclusion."""
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mlb_engine import db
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
        def cleanup():
            with closing(db.connect()) as conn:
                cursor=conn.cursor()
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
            ingest(TEST_GAME,payload(),store,"mlb_api")
            result=materialize_game(root,TEST_GAME)
            self.assertEqual(result["disposition"],"materialized")
            self.assertEqual(materialize_game(root,TEST_GAME)["disposition"],"unchanged")
            changed=fixture()
            changed["gameData"]["venue"]["name"]="Corrected fixture park"
            ingest(TEST_GAME,payload(changed),store,"mlb_api")
            with closing(db.connect()) as conn:
                c=conn.cursor()
                self.assertEqual(c.execute("SELECT COUNT(*) FROM baseball.BatterGameStats WHERE game_pk=?",TEST_GAME).fetchone()[0],0)
            materialize_game(root,TEST_GAME)
            with closing(db.connect()) as conn:
                c=conn.cursor()
                self.assertEqual(c.execute("SELECT COUNT(*) FROM baseball.BatterGameStats WHERE game_pk=?",TEST_GAME).fetchone()[0],2)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM baseball.GameBoxscoreRevision WHERE game_pk=?",TEST_GAME).fetchone()[0],2)
