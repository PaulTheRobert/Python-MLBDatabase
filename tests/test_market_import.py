import copy
import hashlib
import json
import tempfile
import unittest
from datetime import timezone
from pathlib import Path
from unittest.mock import patch

from mlb_engine import market_import as market
from mlb_engine.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "fastball.synthetic.json"
PAYLOAD = FIXTURE.read_bytes()


def sbr_game():
    return {"gameView": {"startDate": "2024-07-01T20:05:00+00:00",
                         "homeTeam": {"fullName": "Synthetic Home"},
                         "awayTeam": {"fullName": "Synthetic Away"},
                         "gameType": "R", "homeTeamScore": 5, "awayTeamScore": 2},
            "odds": {"moneyline": [{"sportsbook": "SampleBook",
                                   "openingLine": {"homeOdds": -120, "awayOdds": 105},
                                   "currentLine": {"homeOdds": -125, "awayOdds": 110}}]}}


def encode(data):
    return json.dumps(data).encode()


class FreeOddsTests(unittest.TestCase):
    def test_fastball_snapshot_prestart_strict(self):
        batch = market.normalize("fastballapi", PAYLOAD)
        self.assertEqual(len(batch.events), 1)
        self.assertEqual(len(batch.quotes), 2)
        self.assertEqual(batch.events[0]["provider_event_id"], "synthetic-odds-fixture")
        self.assertEqual(batch.quotes[0]["captured_utc"].tzinfo, timezone.utc)
        self.assertEqual(batch.quotes[0]["quote_kind"], "snapshot")
        self.assertEqual(batch.rejects[0]["reason"], "capture_not_before_provider_start")

    def test_fastball_unwrapped_and_offset_equivalent(self):
        data = json.loads(PAYLOAD)["data"]
        data["movement"]["SampleBook"][0]["captured_at"] = "2024-07-01T09:00:00-07:00"
        batch = market.normalize("fastballapi", encode(data))
        self.assertEqual(batch.quotes, market.normalize("fastballapi", PAYLOAD).quotes)

    def test_duplicate_quotes_all_quarantined(self):
        data = json.loads(PAYLOAD)
        rows = data["data"]["movement"]["SampleBook"]
        rows.append({**rows[0], "captured_at": "2024-07-01T09:00:00-07:00", "home_ml": -999})
        batch = market.normalize("fastballapi", encode(data))
        self.assertEqual(len(batch.quotes), 1)
        self.assertEqual(sum(r["reason"] == "duplicate_capture_timestamp" for r in batch.rejects), 2)

    def test_reject_naive_time_and_one_sided_bad_prices(self):
        data = json.loads(PAYLOAD)
        rows = data["data"]["movement"]["SampleBook"]
        rows[0]["captured_at"] = "2024-07-01T16:00:00"
        rows[1]["away_ml"] = 0
        batch = market.normalize("fastballapi", encode(data))
        self.assertEqual(len(batch.quotes), 0)
        self.assertIn("invalid_capture_timestamp", [r["reason"] for r in batch.rejects])
        self.assertIn("missing_or_invalid_two_sided_american_prices", [r["reason"] for r in batch.rejects])

    def test_american_format_is_strict(self):
        for value in (True, "105", 99, -99, 100.0, None, 2147483648, -2147483648):
            self.assertFalse(market.american(value), value)
        for value in (100, -100, -150, 130):
            self.assertTrue(market.american(value), value)

    def test_sbr_never_infers_capture_time_or_closing_semantics(self):
        batch = market.normalize("sbr_bulk", encode({"2024-07-01": [sbr_game()]}))
        self.assertEqual(len(batch.events), 1)
        self.assertIsNone(batch.events[0]["provider_event_id"])
        self.assertEqual({q["quote_kind"] for q in batch.quotes}, {"opening_untimed", "current_untimed"})
        self.assertTrue(all(q["captured_utc"] is None for q in batch.quotes))

    def test_holdouts_and_nonregular_excluded_without_reading_prices(self):
        regular = sbr_game()
        spring = copy.deepcopy(regular)
        spring["gameView"]["gameType"] = "S"
        batch = market.normalize("sbr_bulk", encode({"2024-07-01": [regular, spring],
                                                     "2025-06-01": [None],
                                                     "2026-06-01": [None]}))
        self.assertEqual(len(batch.events), 1)
        self.assertEqual(batch.excluded, {"reserved_season": 2, "not_regular_season": 1})
        data = json.loads(PAYLOAD)
        data["data"]["game"]["date"] = "2025-07-01"
        data["data"]["movement"] = None
        batch = market.normalize("fastballapi", encode(data))
        self.assertEqual(batch.excluded["reserved_season"], 1)
        self.assertFalse(batch.events or batch.quotes)

    def test_bookmaker_case_duplicates_quarantined(self):
        game = sbr_game()
        duplicate = {**game["odds"]["moneyline"][0], "sportsbook": "SAMPLEBOOK"}
        game["odds"]["moneyline"].append(duplicate)
        batch = market.normalize("sbr_bulk", encode({"2024-07-01": [game]}))
        self.assertEqual(batch.quotes, [])
        self.assertTrue(all(r["reason"] == "duplicate_bookmaker" for r in batch.rejects))

    def test_sbr_event_locator_is_file_scoped_and_doubleheader_not_collapsed(self):
        first = sbr_game()
        second = copy.deepcopy(first)
        second["gameView"]["startDate"] = "2024-07-01T23:05:00Z"
        batch = market.normalize("sbr_bulk", encode({"2024-07-01": [first, second]}))
        self.assertEqual(len(batch.events), 2)
        self.assertEqual([e["source_locator"] for e in batch.events], ["2024-07-01/1", "2024-07-01/2"])
        self.assertEqual([q["event_ordinal"] for q in batch.quotes], [1, 1, 2, 2])

    def test_scores_do_not_affect_events_or_quotes(self):
        game = sbr_game()
        before = market.normalize("sbr_bulk", encode({"2024-07-01": [game]}))
        game["gameView"].update(homeTeamScore=0, awayTeamScore=999)
        after = market.normalize("sbr_bulk", encode({"2024-07-01": [game]}))
        self.assertEqual(before.events, after.events)
        self.assertEqual(before.quotes, after.quotes)

    def test_archive_deterministic_idempotent_and_hash_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = market.run("fastballapi", FIXTURE, root)
            self.assertEqual(first, market.run("fastballapi", FIXTURE, root))
            raw = root / first["relative_path"]
            self.assertEqual(raw.read_bytes(), PAYLOAD)
            self.assertFalse(first["eligible_for_point_in_time_evaluation"])
            self.assertFalse(first["matched_to_mlb_games"])
            for name, sha in first["artifacts_sha256"].items():
                self.assertEqual(hashlib.sha256((raw.parent / market.SPEC / name).read_bytes()).hexdigest(), sha)
            raw.write_bytes(b"tampered")
            with self.assertRaisesRegex(RuntimeError, "collision/corruption"):
                market.run("fastballapi", FIXTURE, root)

    def test_bad_json_preserved_and_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "input.json"
            raw.write_bytes(b'{"game":{},"game":{}}')
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                market.run("fastballapi", raw, root / "archive")
            archived = list((root / "archive").rglob("source.json"))
            self.assertEqual(len(archived), 1)
            self.assertEqual(archived[0].read_bytes(), raw.read_bytes())

    def test_sql_explicit_and_skipped_without_eligible_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("mlb_engine.market_store.load") as load:
                market.run("fastballapi", FIXTURE, root)
                load.assert_not_called()
                load.return_value = "inserted"
                report = market.run("fastballapi", FIXTURE, root, load_sql=True)
                self.assertEqual(report["sql_disposition"], "inserted")
                load.assert_called_once()
                load.reset_mock()
                raw = root / "empty.json"
                raw.write_bytes(b"{}")
                report = market.run("sbr_bulk", raw, root, load_sql=True)
                self.assertEqual(report["sql_disposition"], "not_loaded")
                load.assert_not_called()

    def test_cli_offline_smoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("builtins.print") as printer, patch("mlb_engine.db.connect", side_effect=AssertionError("Unexpected SQL connection")):
                args = ["import-free-odds", "--provider", "fastballapi", "--file", str(FIXTURE),
                        "--archive-dir", tmp, "--confirm-data-rights"]
                self.assertEqual(main(args), 0)
                report = json.loads(printer.call_args.args[0])
                self.assertEqual(report["paired_quotes"], 2)
                self.assertEqual(report["sql_disposition"], "not_loaded")

    def test_cli_requires_rights_confirmation(self):
        with self.assertRaises(SystemExit) as failure:
            with patch("sys.stderr"):
                main(["import-free-odds", "--provider", "fastballapi", "--file", str(FIXTURE)])
        self.assertEqual(failure.exception.code, 2)
