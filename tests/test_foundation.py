import io
import json
import tempfile
import unittest
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from mlb_engine import db
from mlb_engine.api import ApiError, StatsApi
from mlb_engine.cli import ingest, schedule_ids
from mlb_engine.normalize import FeedError, normalize
from mlb_engine.raw import SnapshotStore

FIXTURE = Path(__file__).parent / "fixtures" / "final_game.synthetic.json"
PAYLOAD = FIXTURE.read_bytes()
GAME_PK = 999000099


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.feed = json.loads(PAYLOAD)

    def parse(self):
        return normalize(json.dumps(self.feed).encode(), expected_game_pk=GAME_PK)

    def test_final_game_and_row_contracts(self):
        rows = self.parse()
        self.assertEqual(rows.game["game_pk"], GAME_PK)
        self.assertEqual(rows.game["game_type"], "R")
        self.assertEqual(rows.game["official_date"], date(2026, 7, 14))
        self.assertEqual(rows.game["scheduled_start_utc"], datetime(2026, 7, 15, 2, 15))
        self.assertEqual((rows.game["home_runs"], rows.game["away_runs"]), (1, 0))
        self.assertEqual(len(rows.plays), 2)
        self.assertEqual(len(rows.pitches), 4)
        self.assertEqual(set(rows.game) | {"payload_sha256", "observed_at_utc"}, set(db.GAME_COLUMNS))
        for row in rows.plays:
            self.assertEqual(set(row), set(db.PLAY_COLUMNS))
        for row in rows.pitches:
            self.assertEqual(set(row), set(db.PITCH_COLUMNS))
        self.assertEqual(rows.pitches[-1]["event_index"], 1)

    def test_missing_measurements_are_null_not_zero(self):
        rows = self.parse()
        self.assertEqual(rows.pitches[0]["plate_x"], 0)
        self.assertEqual(rows.pitches[0]["spin_rate"], 2300)
        self.assertIsNone(rows.pitches[1]["spin_rate"])
        self.assertIsNone(rows.pitches[1]["start_speed"])
        self.assertIsNone(rows.pitches[1]["launch_speed"])
        self.assertEqual(rows.pitches[-1]["launch_speed"], 102.5)
        self.assertFalse(rows.pitches[0]["is_ball"])

    def test_nonfinal_game_rejected(self):
        self.feed["gameData"]["status"]["detailedState"] = "Postponed"
        with self.assertRaisesRegex(FeedError, "not a supported final"):
            self.parse()

    def test_official_rain_shortened_final_accepted(self):
        self.feed["gameData"]["status"]["detailedState"] = "Completed Early: Rain"
        self.assertEqual(self.parse().game["status"], "Completed Early: Rain")

    def test_completed_early_reason_still_requires_abstract_final(self):
        self.feed["gameData"]["status"].update(
            abstractGameState="Live", detailedState="Completed Early: Rain")
        with self.assertRaisesRegex(FeedError, "not a supported final"):
            self.parse()

    def test_suspended_or_cancelled_abstract_final_is_not_accepted(self):
        for status in ("Suspended", "Cancelled", "Postponed", "Delayed: Rain"):
            with self.subTest(status=status):
                self.feed["gameData"]["status"]["detailedState"] = status
                with self.assertRaisesRegex(FeedError, "not a supported final"):
                    self.parse()

    def add_terminal_advisory(self):
        self.feed["gameData"]["status"]["detailedState"] = "Completed Early: Rain"
        plays = self.feed["liveData"]["plays"]["allPlays"]
        advisory = deepcopy(plays[-1])
        advisory["atBatIndex"] = max(p["atBatIndex"] for p in plays) + 1
        advisory["about"].update(isComplete=False, isScoringPlay=False, hasOut=False)
        advisory["result"].update(event="Game Advisory", eventType="game_advisory",
                                  isOut=False, rbi=0, homeScore=1, awayScore=0)
        advisory["playEvents"] = [{"isPitch":False}]
        plays.append(advisory)
        return plays, advisory

    def test_shortened_final_terminal_advisory_preserved(self):
        _, advisory = self.add_terminal_advisory()
        rows = self.parse()
        self.assertEqual(len(rows.plays), 3)
        self.assertEqual(len(rows.pitches), 4)
        self.assertEqual(rows.plays[-1]["at_bat_index"], advisory["atBatIndex"])
        self.assertEqual(rows.plays[-1]["event_type"], "game_advisory")
        self.assertIs(rows.plays[-1]["is_complete"], False)

    def test_incomplete_competitive_play_remains_rejected(self):
        self.feed["gameData"]["status"]["detailedState"] = "Completed Early: Rain"
        self.feed["liveData"]["plays"]["allPlays"][-1]["about"]["isComplete"] = False
        with self.assertRaisesRegex(FeedError,"Incomplete play"):
            self.parse()

    def test_incomplete_advisory_requires_early_final_and_terminal_position(self):
        plays, advisory = self.add_terminal_advisory()
        self.feed["gameData"]["status"]["detailedState"] = "Final"
        with self.assertRaisesRegex(FeedError,"Incomplete play"):
            self.parse()
        self.feed["gameData"]["status"]["detailedState"] = "Completed Early: Rain"
        plays.insert(1, plays.pop())
        with self.assertRaisesRegex(FeedError,"Incomplete play"):
            self.parse()

    def test_incomplete_advisory_requires_matching_scores_and_non_scoring(self):
        for case in ("score", "previous_score", "missing_boxscore", "scoring", "out", "about_out", "rbi"):
            with self.subTest(case=case):
                self.setUp()
                plays, advisory = self.add_terminal_advisory()
                if case == "score": advisory["result"]["homeScore"] = 2
                elif case == "previous_score": plays[-2]["result"]["homeScore"] = 0
                elif case == "missing_boxscore": del self.feed["liveData"]["boxscore"]
                elif case == "scoring": advisory["about"]["isScoringPlay"] = True
                elif case == "out": advisory["result"]["isOut"] = True
                elif case == "about_out": advisory["about"]["hasOut"] = True
                elif case == "rbi": advisory["result"]["rbi"] = 1
                with self.assertRaisesRegex(FeedError,"Incomplete play"):
                    self.parse()

    def test_mismatched_game_id_rejected(self):
        with self.assertRaisesRegex(FeedError, "does not match"):
            normalize(PAYLOAD, expected_game_pk=1)

    def test_actual_game_type_not_hardcoded(self):
        self.feed["gameData"]["game"]["type"] = "S"
        self.assertEqual(self.parse().game["game_type"], "S")

    def test_duplicate_play_rejected(self):
        plays = self.feed["liveData"]["plays"]["allPlays"]
        plays.append(deepcopy(plays[0]))
        with self.assertRaisesRegex(FeedError, "Duplicate atBatIndex"):
            self.parse()

    def test_duplicate_pitch_rejected(self):
        events = self.feed["liveData"]["plays"]["allPlays"][0]["playEvents"]
        events.append(deepcopy(events[0]))
        with self.assertRaisesRegex(FeedError, "Duplicate pitch"):
            self.parse()

    def test_reconcile_boxscore_and_linescore(self):
        self.feed["liveData"]["boxscore"]["teams"]["home"]["teamStats"]["batting"]["runs"] = 2
        with self.assertRaisesRegex(FeedError, "boxscore runs disagree"):
            self.parse()

    def test_reconcile_last_play_score(self):
        self.feed["liveData"]["plays"]["allPlays"][-1]["result"]["homeScore"] = 2
        with self.assertRaisesRegex(FeedError, "Last play score"):
            self.parse()

    def test_bad_measurement_rejected(self):
        self.feed["liveData"]["plays"]["allPlays"][0]["playEvents"][0]["pitchData"]["startSpeed"] = "bad value"
        with self.assertRaisesRegex(FeedError, "Invalid numeric"):
            self.parse()

    def test_missing_optional_boxscore_not_manufactured(self):
        del self.feed["liveData"]["boxscore"]
        self.assertEqual(self.parse().game["home_runs"], 1)


class RawTests(unittest.TestCase):
    def test_raw_payload_idempotent_and_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp))
            one = store.put(GAME_PK, PAYLOAD, source="file_replay", observed_at=datetime(2027, 1, 1, tzinfo=timezone.utc))
            two = store.put(GAME_PK, PAYLOAD, source="file_replay", observed_at=datetime(2027, 1, 2, tzinfo=timezone.utc))
            self.assertEqual(one.sha256, two.sha256)
            self.assertEqual((Path(tmp) / one.relative_path).read_bytes(), PAYLOAD)
            self.assertEqual(len(list((Path(tmp) / "game").rglob("*.json"))), 1)
            self.assertEqual(len(list((Path(tmp) / "observations").rglob("*.json"))), 2)
            three = store.put(GAME_PK, PAYLOAD + b"\n", source="file_replay")
            self.assertNotEqual(one.sha256, three.sha256)

    def test_collision_or_disk_corruption_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp))
            snapshot = store.put(GAME_PK, PAYLOAD, source="file_replay")
            (Path(tmp) / snapshot.relative_path).write_bytes(b"corrupt")
            with self.assertRaisesRegex(RuntimeError, "collision/corruption"):
                store.put(GAME_PK, PAYLOAD, source="file_replay")


class ApiTests(unittest.TestCase):
    def test_fetch_uses_https_path_and_timeout(self):
        opener = Mock(return_value=io.BytesIO(PAYLOAD))
        api = StatsApi(opener=opener, timeout=10)
        self.assertEqual(api.game_feed(GAME_PK), PAYLOAD)
        self.assertEqual(opener.call_args.args[0].full_url, f"https://statsapi.mlb.com/api/v1.1/game/{GAME_PK}/feed/live")
        self.assertEqual(opener.call_args.kwargs["timeout"], 10)

    def test_transient_http_retry(self):
        err = HTTPError("https://example.com", 429, "rate limit", {"Retry-After": "2"}, io.BytesIO())
        opener = Mock(side_effect=[err, io.BytesIO(PAYLOAD)])
        sleep = Mock()
        self.assertEqual(StatsApi(opener=opener, sleep=sleep).game_feed(GAME_PK), PAYLOAD)
        sleep.assert_called_once_with(2)

    def test_nonretryable_http_failure(self):
        err = HTTPError("https://example.com", 404, "missing", {}, io.BytesIO())
        opener = Mock(side_effect=err)
        with self.assertRaisesRegex(ApiError, "HTTP 404"):
            StatsApi(opener=opener).game_feed(GAME_PK)
        self.assertEqual(opener.call_count, 1)

    def test_network_failure_is_bounded(self):
        opener = Mock(side_effect=URLError("offline"))
        sleep = Mock()
        with self.assertRaises(ApiError):
            StatsApi(opener=opener, attempts=3, sleep=sleep).game_feed(GAME_PK)
        self.assertEqual(opener.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_invalid_json_rejected(self):
        with self.assertRaisesRegex(ApiError, "Invalid JSON"):
            StatsApi(opener=Mock(return_value=io.BytesIO(b"not json"))).game_feed(GAME_PK)


class CliTests(unittest.TestCase):
    def test_final_regular_season_schedule_deduplicated(self):
        final = {"abstractGameState": "Final", "detailedState": "Final"}
        games = [{"gamePk": 100, "gameType": "R", "status": final},
                 {"gamePk": 100, "gameType": "R", "status": final},
                 {"gamePk": 101, "gameType": "S", "status": final},
                 {"gamePk": 102, "gameType": "R", "status": {"abstractGameState": "Live", "detailedState": "In Progress"}}]
        schedule = {"dates": [{"games": games}]}
        self.assertEqual(schedule_ids(schedule, game_type="R"), [100])
        self.assertEqual(schedule_ids(schedule, game_type=None), [100, 101])

    def test_validate_only_does_not_connect(self):
        with tempfile.TemporaryDirectory() as tmp, patch("mlb_engine.db.load_game") as load:
            result = ingest(GAME_PK, PAYLOAD, SnapshotStore(Path(tmp)), "file_replay", validate_only=True)
            self.assertEqual(result["disposition"], "validated")
            self.assertEqual(result["pitches"], 4)
            load.assert_not_called()

    def test_failed_validation_archives_raw(self):
        with tempfile.TemporaryDirectory() as tmp, patch("mlb_engine.db.load_game") as load:
            feed = json.loads(PAYLOAD)
            feed["gameData"]["status"]["detailedState"] = "Postponed"
            with self.assertRaises(FeedError):
                ingest(GAME_PK, json.dumps(feed).encode(), SnapshotStore(Path(tmp)), "file_replay")
            self.assertEqual(len(list((Path(tmp) / "game").rglob("*.json"))), 1)
            load.assert_not_called()


class SqlContractTests(unittest.TestCase):
    def test_migration_batches(self):
        script = "SELECT 1;\nGO\nCREATE VIEW x AS SELECT 2 AS n;\nGO\n"
        self.assertEqual(db.split_batches(script), ["SELECT 1;", "CREATE VIEW x AS SELECT 2 AS n;"])
        file = Path(__file__).parents[1] / "src/mlb_engine/migrations/001_initial.sql"
        statements = db.split_batches(file.read_text())
        self.assertTrue(statements[-1].startswith("CREATE VIEW"))
        for table, columns in (("Game", db.GAME_COLUMNS), ("Play", db.PLAY_COLUMNS), ("Pitch", db.PITCH_COLUMNS)):
            match = next(s for s in statements if f"CREATE TABLE [baseball].[{table}]" in s)
            for col in columns:
                self.assertIn(f"[{col}]", match)

    def test_parameterized_sql_has_expected_number_of_placeholders(self):
        sql = db.insert_sql("[baseball].[Pitch]", db.PITCH_COLUMNS)
        self.assertEqual(sql.count("?"), len(db.PITCH_COLUMNS))


if __name__ == "__main__":
    unittest.main()
