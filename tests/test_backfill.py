import hashlib
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from mlb_engine import backfill
from mlb_engine.cli import ingest
from mlb_engine.raw import SnapshotStore
from test_foundation import PAYLOAD, GAME_PK

FINAL = {"abstractGameState": "Final", "detailedState": "Final"}
POSTPONED = {"abstractGameState": "Preview", "detailedState": "Postponed"}
DAY = date(2026, 7, 14)


def event(gid, status=FINAL, gt="R"):
    return {"gamePk": gid, "gameType": gt, "status": status}


def response(day, games):
    return {"dates": [{"date": day.isoformat(), "games": games}], "totalGames": len(games)}


class DiscoveryTests(unittest.TestCase):
    def test_chunking_preserves_regular_season_and_excluded_games(self):
        api = Mock()
        api.schedule.side_effect = [
            response(DAY, [event(1), event(2, POSTPONED), event(3, gt="S")]),
            response(date(2026, 7, 15), [event(2), event(4, POSTPONED)]),
        ]
        result = backfill.discover(api, DAY, date(2026, 7, 15), "R", chunk_days=1)
        self.assertEqual([(g.game_pk, g.eligible) for g in result], [(1, True), (2, True), (4, False)])
        self.assertEqual(api.schedule.call_count, 2)
        self.assertEqual(result[1].schedule_date, date(2026, 7, 15))

    def conflicting_api(self, *, official=DAY, feed_gid=1, feed_type="R", feed_status=FINAL):
        api = Mock()
        later = date(2026, 7, 15)
        api.schedule.side_effect = [response(DAY, [event(1)]),
                                    response(later, [event(1), event(2)])]
        api.game_feed.return_value = json.dumps({
            "gamePk": feed_gid, "gameData": {
                "game": {"pk": feed_gid, "type": feed_type},
                "status": feed_status,
                "datetime": {"officialDate": official.isoformat()}
            }
        }).encode()
        return api, later

    def test_conflicting_final_dates_use_verified_official_date(self):
        api, later = self.conflicting_api(official=date(2026, 7, 15))
        with self.assertLogs("mlb_engine.backfill", level="WARNING") as logs:
            result = backfill.discover(api, DAY, later, "R", chunk_days=1)
        self.assertEqual([(g.game_pk, g.schedule_date) for g in result], [(1,later),(2,later)])
        api.game_feed.assert_called_once_with(1)
        self.assertIn("Resolved conflicting final schedule entries", logs.output[0])

    def test_duplicate_final_dates_keep_original_official_date(self):
        api, later = self.conflicting_api()
        with self.assertLogs("mlb_engine.backfill", level="WARNING"):
            result = backfill.discover(api, DAY, later, "R", chunk_days=1)
        self.assertEqual([(g.game_pk, g.schedule_date) for g in result], [(1,DAY),(2,later)])

    def test_official_date_outside_window_preserves_observed_entry(self):
        api, later = self.conflicting_api(official=date(2026, 6, 1))
        with self.assertLogs("mlb_engine.backfill", level="WARNING"):
            result = backfill.discover(api, DAY, later, "R", chunk_days=1)
        self.assertEqual(result[0].schedule_date, DAY)
        self.assertEqual(len(result), 2)

    def test_same_day_identical_final_entries_do_not_fetch(self):
        api = Mock()
        api.schedule.return_value = response(DAY, [event(1), event(1), event(2)])
        result = backfill.discover(api, DAY, DAY, "R")
        self.assertEqual([g.game_pk for g in result], [1,2])
        api.game_feed.assert_not_called()

    def test_same_day_conflicting_status_uses_feed_detail(self):
        other = {"abstractGameState":"Final", "detailedState":"Game Over"}
        api, _ = self.conflicting_api(feed_status=other)
        api.schedule.side_effect = None
        api.schedule.return_value = response(DAY, [event(1),event(1,other)])
        with self.assertLogs("mlb_engine.backfill", level="WARNING"):
            result = backfill.discover(api, DAY, DAY, "R")
        self.assertEqual(result[0].source_status, "Game Over")

    def test_conflicting_final_invalid_authoritative_header_aborts(self):
        for kwargs in ({"feed_gid":123}, {"feed_type":"S"}, {"feed_status":POSTPONED}):
            with self.subTest(kwargs=kwargs):
                api, later = self.conflicting_api(**kwargs)
                with self.assertRaisesRegex(ValueError, "Unable to reconcile"):
                    backfill.discover(api, DAY, later, "R", chunk_days=1)

    def test_conflicting_final_malformed_feed_aborts(self):
        api, later = self.conflicting_api()
        api.game_feed.return_value = b"invalid json"
        with self.assertRaisesRegex(ValueError, "Unable to reconcile"):
            backfill.discover(api, DAY, later, "R", chunk_days=1)

    def test_bad_schedule_count_aborts(self):
        api = Mock()
        payload = response(DAY, [event(1)])
        payload["totalGames"] = 5
        api.schedule.return_value = payload
        with self.assertRaisesRegex(ValueError, "count mismatch"):
            backfill.discover(api, DAY, DAY, "R")

    def test_outside_date_aborts(self):
        api = Mock()
        api.schedule.return_value = response(date(2026, 7, 15), [event(1)])
        with self.assertRaisesRegex(ValueError, "outside"):
            backfill.discover(api, DAY, DAY, "R")

    def test_job_name_normalized_and_validated(self):
        self.assertEqual(backfill.job_name("Regular-2026"), "regular-2026")
        with self.assertRaises(ValueError):
            backfill.job_name("../oops")

    def test_only_explicit_regular_or_other_type(self):
        with self.assertRaises(ValueError):
            backfill.discover(Mock(), DAY, DAY, "ALL")


class ProcessingTests(unittest.TestCase):
    def test_failed_only_candidate_selection_excludes_pending(self):
        conn = Mock()
        cursor = conn.cursor.return_value
        cursor.execute.return_value.fetchall.return_value = [(123,"R")]
        checkpoints = backfill.Checkpoints(conn,"test-job",Path("."))
        self.assertEqual(checkpoints.candidates(1,False,True),[(123,"R")])
        query = cursor.execute.call_args.args[0]
        self.assertIn("AND status='failed'",query)
        self.assertNotIn("status IN",query)
        conn.commit.assert_called_once()

    def test_retry_modes_are_mutually_exclusive(self):
        with self.assertRaisesRegex(ValueError,"Choose either"):
            backfill.run("test",Path("."),Mock(),retry_failed=True,failed_only=True)

    def test_skip_success_failure_and_continue(self):
        queue = Mock()
        queue.existing_hash.side_effect = ["a"*64, None, None, None]
        def load(gid, game_type):
            if gid == 3:
                raise ValueError("fixture failure")
            return {"game_pk": gid, "disposition": "inserted", "sha256": "b"*64}
        emitted = []
        backfill.process_batch(queue, [(1,"R"), (2,"R"), (3,"R"), (4,"R")], load,
                               emit=emitted.append)
        self.assertEqual([r["disposition"] for r in emitted], ["already_loaded", "inserted", "failed", "inserted"])
        queue.complete.assert_any_call(1, "skipped", "already_loaded", "a"*64)
        queue.complete.assert_any_call(4, "loaded", "inserted", "b"*64)
        queue.failed.assert_called_once_with(3, "ValueError: fixture failure")
        self.assertEqual(queue.begin.call_count, 4)

    def test_interrupt_leaves_candidate_eligible_for_resume(self):
        queue = Mock()
        queue.existing_hash.return_value = None
        with self.assertRaises(KeyboardInterrupt):
            backfill.process_batch(queue, [(1, "R")], Mock(side_effect=KeyboardInterrupt), emit=Mock())
        queue.begin.assert_called_once_with(1)
        queue.failed.assert_not_called()
        queue.complete.assert_not_called()

    def test_broken_stdout_does_not_mark_committed_game_failed(self):
        queue = Mock()
        queue.existing_hash.return_value = "a"*64
        with self.assertRaises(BrokenPipeError):
            backfill.process_batch(queue, [(1,"R")], Mock(), emit=Mock(side_effect=BrokenPipeError))
        queue.complete.assert_called_once()
        queue.failed.assert_not_called()

    def test_refresh_existing_reloads_candidate(self):
        queue = Mock()
        loader = Mock(return_value={"disposition": "unchanged", "sha256": "b"*64})
        backfill.process_batch(queue, [(1,"R")], loader, emit=Mock(), refresh_existing=True)
        queue.existing_hash.assert_not_called()
        loader.assert_called_once_with(1,"R")

    def test_validate_only_is_not_a_committed_load(self):
        queue = Mock()
        queue.existing_hash.return_value = None
        backfill.process_batch(queue, [(1,"R")],
            Mock(return_value={"disposition": "validated", "sha256": "b"*64}), emit=Mock())
        queue.complete.assert_not_called()
        queue.failed.assert_called_once()

    def test_file_verification_missing_corrupt_or_outside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            digest = hashlib.sha256(PAYLOAD).hexdigest()
            (root / "test.json").write_bytes(PAYLOAD)
            self.assertTrue(backfill.file_matches(root, "test.json", digest))
            self.assertFalse(backfill.file_matches(root, "test.json", "a"*64))
            self.assertFalse(backfill.file_matches(root, "missing.json", digest))
            self.assertFalse(backfill.file_matches(root, "../outside.json", digest))

    def test_game_type_disagreement_does_not_load(self):
        with tempfile.TemporaryDirectory() as tmp, patch("mlb_engine.db.load_game") as load:
            with self.assertRaisesRegex(ValueError, "source type"):
                ingest(GAME_PK, PAYLOAD, SnapshotStore(Path(tmp)), "file_replay", expected_game_type="S")
            load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
