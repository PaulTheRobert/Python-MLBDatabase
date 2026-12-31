import csv
import io
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from mlb_engine import market_import as odds, market_match as m
from mlb_engine.cli import main


DAY = date(2024, 7, 1)
START = odds.timestamp("2024-07-01T20:05:00Z")
GAME = m.Game(999000101, 2024, "R", DAY, START, 137, 119, "a" * 64)


def fixture(event_id="fiction-1", home="San Francisco Giants", away="LA Dodgers",
            start="2024-07-01T20:05:00Z", day="2024-07-01", marker="one"):
    return {"game": {"game_id": event_id, "season_type": "regular", "season": int(day[:4]),
                     "date": day, "starts_at": start, "home": {"name": home}, "away": {"name": away}},
            "movement": {"samplebook": [{"captured_at": "2024-06-30T19:00:00Z", "home_ml": -120, "away_ml": 110}]},
            "marker": marker}


def sbr_event(start="2024-07-01T20:05:00Z"):
    return {"gameView": {"gameType": "R", "startDate": start,
                         "homeTeam": {"fullName": "San Francisco Giants"},
                         "awayTeam": {"fullName": "Los Angeles Dodgers"}},
            "odds": {"moneyline": [{"sportsbook": "Samplebook", "openingLine": {"homeOdds": -120, "awayOdds": 110},
                                   "currentLine": {"homeOdds": -140, "awayOdds": 130}}]}}


def audit(count):
    return {"job_name": "season-2024", "start_date": "2024-01-01", "end_date": "2024-12-31", "game_type": "R",
            "status": "queue_reconciled", "archive_verification": "size_and_sha256",
            "counts": dict.fromkeys(("eligible", "canonical_games", "current_boxscores", "archive_files_verified"), count),
            "affected_games": {"error": 0, "incomplete": 0}}


class MatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.n = 0

    def archive(self, payload=None, provider="fastballapi"):
        self.n += 1
        source = self.root / f"source-{self.n}.json"
        source.write_bytes(m.json_bytes(fixture() if payload is None else payload))
        report, _ = odds.archive(provider, source, self.root / "archive")
        return (self.root / "archive" / report["relative_path"]).parent / odds.SPEC

    def catalog(self, games=None, *, synthetic=True, verification=None):
        self.n += 1
        d = self.root / f"catalog-{self.n}"
        m.write_catalog(d, 2024, [GAME] if games is None else games, verification, synthetic_only=synthetic)
        return d

    def run_match(self, imports, games=None, catalogs=None):
        self.n += 1
        out = self.root / f"result-{self.n}"
        result = m.match(imports, [self.catalog(games)] if catalogs is None else catalogs, out, synthetic_only=True)
        payload = (out / "matches.csv").read_bytes()
        self.assertEqual(m.sha(payload), result["matches_sha256"])
        return result, list(csv.DictReader(io.StringIO(payload.decode())))

    def test_aliases_all_thirty_teams_and_historical_names(self):
        for year in range(2021, 2025):
            aliases = m.aliases_for(year)
            self.assertEqual(len(set(aliases.values())), 30)
            self.assertEqual(aliases[m.alias_key("  LA   Dodgers ")], 119)
            self.assertNotIn("los angeles", aliases)
            self.assertEqual(aliases[m.alias_key("Oakland A's")], 133)
        self.assertEqual(m.aliases_for(2021)["cleveland indians"], 114)
        self.assertNotIn("cleveland indians", m.aliases_for(2024))
        self.assertEqual(m.aliases_for(2024)["cleveland guardians"], 114)
        self.assertEqual(m.aliases_for(2025), {})

    def test_exact_match_uses_mlb_identity_and_never_marks_quote_eligible(self):
        report, rows = self.run_match([self.archive()])
        self.assertEqual(report["matched_events"], 1)
        self.assertEqual(report["distinct_games"], 1)
        self.assertFalse(report["eligible_for_point_in_time_evaluation"])
        self.assertFalse(report["quotes_reconciled"])
        self.assertEqual(rows[0]["game_pk"], str(GAME.game_pk))
        self.assertEqual(rows[0]["game_payload_sha256"], GAME.payload_sha256)
        self.assertNotIn("home_price_american", rows[0])
        self.assertNotIn("home_win", rows[0])

    def test_unknown_and_reversed_orientation_never_match(self):
        for payload, reason in [(fixture(away="Los Angeles"), "unknown_team_alias"),
                                (fixture(home="LA Dodgers", away="SF Giants"), "orientation_mismatch"),
                                (fixture(home="SF Giants", away="San Francisco Giants"), "same_team_alias"),
                                (fixture(away="New York Yankees"), "no_oriented_game_on_date")]:
            report, rows = self.run_match([self.archive(payload)])
            self.assertEqual(report["statuses"], {reason: 1})
            self.assertEqual(rows[0]["game_pk"], "")

    def test_start_tolerance_is_fixed_and_conservative(self):
        for start, expected in [("2024-07-01T21:05:00Z", "matched"),
                                ("2024-07-01T21:05:01Z", "start_outside_tolerance")]:
            report, _ = self.run_match([self.archive(fixture(start=start))])
            self.assertEqual(report["statuses"], {expected: 1})

    def test_utc_date_rollover_only_when_explicit(self):
        game = replace(GAME, scheduled_start_utc=odds.timestamp("2024-07-02T02:05:00Z"))
        report, _ = self.run_match([self.archive(fixture(start="2024-07-02T02:05:00Z", day="2024-07-02"))], [game])
        self.assertEqual(report["matched_events"], 1)
        report, _ = self.run_match([self.archive(fixture(start="2024-07-02T02:05:00Z", day="2024-07-03"))], [game])
        self.assertEqual(report["matched_events"], 0)

    def test_doubleheader_same_start_quarantined(self):
        second = replace(GAME, game_pk=999000102, payload_sha256="b"*64)
        report, rows = self.run_match([self.archive()], [GAME, second])
        self.assertEqual(report["statuses"], {"ambiguous_candidates": 1})
        self.assertEqual(rows[0]["candidate_game_pks"], "999000101;999000102")
        self.assertEqual(rows[0]["game_pk"], "")

    def test_doubleheader_distinct_start_requires_unique_exact_start(self):
        second = replace(GAME, game_pk=999000102, scheduled_start_utc=odds.timestamp("2024-07-01T23:05:00Z"))
        report, rows = self.run_match([self.archive(fixture(start="2024-07-01T23:05:00Z"))], [GAME, second])
        self.assertEqual(rows[0]["game_pk"], str(second.game_pk))
        report, rows = self.run_match([self.archive(fixture(start="2024-07-01T23:15:00Z"))], [GAME, second])
        self.assertEqual(report["statuses"], {"doubleheader_requires_exact_start": 1})
        self.assertEqual(rows[0]["game_pk"], "")

    def test_doubleheader_utc_rollover_still_requires_exact_start(self):
        second = replace(GAME, game_pk=999000102, scheduled_start_utc=odds.timestamp("2024-07-02T02:05:00Z"))
        report, _ = self.run_match([self.archive(fixture(day="2024-07-02", start="2024-07-02T02:15:00Z"))], [GAME, second])
        self.assertEqual(report["statuses"], {"doubleheader_requires_exact_start": 1})

    def test_missing_catalog_season_is_explicit(self):
        report, rows = self.run_match([self.archive(fixture(day="2023-07-01", start="2023-07-01T20:05:00Z"))])
        self.assertEqual(report["statuses"], {"catalog_season_missing": 1})
        self.assertEqual(rows[0]["game_pk"], "")

    def test_two_candidates_inside_tolerance_no_nearest_guess(self):
        second = replace(GAME, game_pk=999000102, scheduled_start_utc=odds.timestamp("2024-07-01T20:15:00Z"))
        report, _ = self.run_match([self.archive()], [GAME, second])
        self.assertEqual(report["statuses"], {"ambiguous_candidates": 1})

    def test_overlapping_same_provider_id_keeps_all_evidence_without_dedup_prices(self):
        first, second = self.archive(), self.archive(fixture(marker="two"))
        report, rows = self.run_match([first, second])
        self.assertEqual((report["matched_events"], report["distinct_games"], report["overlapping_provider_game_groups"]), (2, 1, 1))
        self.assertTrue(all(r["matched_source_event_count"] == "2" for r in rows))
        self.assertEqual(len({r["source_sha256"] for r in rows}), 2)

    def test_reused_provider_id_conflicting_match_quarantined(self):
        second_game = replace(GAME, game_pk=999000102, official_date=date(2024, 7, 2),
                              scheduled_start_utc=odds.timestamp("2024-07-02T20:05:00Z"))
        first = self.archive()
        second = self.archive(fixture(day="2024-07-02", start="2024-07-02T20:05:00Z"))
        report, rows = self.run_match([first, second], [GAME, second_game])
        self.assertEqual(report["statuses"], {"provider_event_id_conflict": 2})
        self.assertTrue(all(not r["game_pk"] for r in rows))

    def test_reused_provider_id_with_unmatched_observation_quarantines_matched(self):
        report, _ = self.run_match([self.archive(), self.archive(fixture(start="2024-07-01T23:05:00Z"))])
        self.assertEqual(report["statuses"], {"provider_event_id_conflict": 2})

    def test_distinct_ids_for_same_provider_game_and_duplicate_sbr_events_quarantined(self):
        report, _ = self.run_match([self.archive(), self.archive(fixture(event_id="fiction-2"))])
        self.assertEqual(report["statuses"], {"multiple_source_events_for_game": 2})
        report, _ = self.run_match([self.archive({"2024-07-01": [sbr_event(), sbr_event()]}, "sbr_bulk")])
        self.assertEqual(report["statuses"], {"multiple_source_events_for_game": 2})

    def test_different_providers_match_same_game_without_combining_quotes(self):
        report, _ = self.run_match([self.archive(), self.archive({"2024-07-01": [sbr_event()]}, "sbr_bulk")])
        self.assertEqual((report["matched_events"], report["distinct_games"]), (2, 1))
        self.assertFalse(report["eligible_for_point_in_time_evaluation"])

    def test_input_order_independent_artifacts(self):
        a, b = self.archive(), self.archive(fixture(marker="two"))
        catalog = self.catalog()
        r1, rows1 = self.run_match([a, b], catalogs=[catalog])
        r2, rows2 = self.run_match([b, a], catalogs=[catalog])
        self.assertEqual(r1, r2)
        self.assertEqual(rows1, rows2)

    def test_duplicate_import_catalog_and_output_refused(self):
        source, catalog = self.archive(), self.catalog()
        with self.assertRaisesRegex(ValueError, "Duplicate source"):
            self.run_match([source, source], catalogs=[catalog])
        with self.assertRaisesRegex(ValueError, "Duplicate catalog"):
            self.run_match([source], catalogs=[catalog, catalog])
        with self.assertRaisesRegex(ValueError, "already exists"):
            m.match([source], [catalog], self.root, synthetic_only=True)

    def test_tampered_source_or_normalized_rows_refused(self):
        source = self.archive()
        file = source / "events.csv"
        file.write_bytes(file.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "artifact mismatch"):
            self.run_match([source])
        source = self.archive(fixture(marker="different"))
        raw = source.parent / "source.json"
        raw.write_bytes(raw.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "hash or size mismatch"):
            self.run_match([source])

    def test_catalog_tamper_incomplete_or_wrong_year_refused(self):
        catalog = self.catalog()
        games = catalog / "games.csv"
        games.write_bytes(games.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "Catalog hash mismatch"):
            self.run_match([self.archive()], catalogs=[catalog])
        bad = audit(1)
        bad["status"] = "incomplete"
        with self.assertRaisesRegex(ValueError, "reconciled"):
            self.catalog(synthetic=False, verification=bad)
        with self.assertRaisesRegex(ValueError, "development"):
            m.write_catalog(self.root / "forbidden", 2025, [replace(GAME, season=2025)], synthetic_only=True)
        with self.assertRaisesRegex(ValueError, "synthetic flag"):
            m.match([self.archive()], [self.catalog()], self.root / "real-output")

    def test_catalog_rejects_nonregular_duplicate_or_unknown_ids(self):
        for games in ([GAME, GAME], [replace(GAME, game_type="S")], [replace(GAME, away_team_id=999)]):
            with self.assertRaisesRegex(ValueError, "canonical game identity"):
                self.catalog(games)

    def test_production_catalog_requires_real_audit_contract(self):
        with self.assertRaisesRegex(ValueError, "reconciled"):
            self.catalog(synthetic=False)
        catalog = self.catalog(synthetic=False, verification=audit(1))
        with patch("mlb_engine.db.connect", side_effect=AssertionError("SQL not allowed")):
            report = m.match([self.archive()], [catalog], self.root / "result")
        self.assertFalse(report["synthetic_only"])
        self.assertEqual(report["matched_events"], 1)

    def test_export_refuses_reserved_season_before_any_db_read(self):
        with patch("mlb_engine.db.connect") as connect:
            with self.assertRaisesRegex(ValueError, "development"):
                m.export_catalog(2025, self.root, self.root / "catalog")
            connect.assert_not_called()

    def test_export_wrong_canonical_scope_blocks_prior_to_audit(self):
        conn = MagicMock()
        conn.cursor.return_value.execute.return_value.fetchone.side_effect = [(date(2024,1,1), date(2024,12,31), "R"), (1,)]
        with patch("mlb_engine.db.connect", return_value=conn), patch("mlb_engine.quality.audit") as checker:
            with self.assertRaisesRegex(ValueError, "out-of-scope"):
                m.export_catalog(2024, self.root, self.root / "catalog")
            checker.assert_not_called()

    def test_export_scope_read_only_audit_and_validated_rows(self):
        c1, c2 = MagicMock(), MagicMock()
        c1.cursor.return_value.execute.return_value.fetchone.side_effect = [(date(2024,1,1), date(2024,12,31), "R"), (0,)]
        c2.cursor.return_value.execute.return_value.fetchall.return_value = [
            (GAME.game_pk, 2024, "R", DAY, START.replace(tzinfo=None), GAME.home_team_id, GAME.away_team_id, GAME.payload_sha256)]
        with patch("mlb_engine.db.connect", side_effect=[c1, c2]), patch("mlb_engine.quality.audit", return_value=audit(1)) as checker:
            report = m.export_catalog(2024, self.root, self.root / "catalog")
        checker.assert_called_once_with("season-2024", self.root, verify_hashes=True)
        self.assertEqual(report["game_count"], 1)
        self.assertFalse(report["synthetic_only"])
        self.assertEqual(m.load_catalog(self.root / "catalog", synthetic_only=False)[0][GAME.game_pk], GAME)
        c1.close.assert_called_once()
        c2.close.assert_called_once()

    def test_cli_synthetic_smoke_gets_no_sql_or_network(self):
        with patch("mlb_engine.db.connect", side_effect=AssertionError("SQL not allowed")), \
             patch("mlb_engine.api.StatsApi.game_feed", side_effect=AssertionError("No HTTP")), \
             patch("builtins.print") as printer:
            self.assertEqual(main(["smoke-match-odds", "--output-dir", str(self.root / "smoke")]), 0)
        report = json.loads(printer.call_args.args[0])
        self.assertTrue(report["synthetic_only"])
        self.assertEqual(report["matched_events"], 1)
