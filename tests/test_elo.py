import csv
import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from mlb_engine import baseline, elo, features
from test_features import game


class EloTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.exports = 0

    def g(self, gid, day, **kwargs):
        return game(gid, day, season=2023, **kwargs)

    def dataset(self, games, *, year=2023, synthetic=False):
        self.exports += 1
        report = {"job_name": f"season-{year}", "start_date": f"{year}-01-01",
                  "end_date": f"{year}-12-31", "status": "queue_reconciled",
                  "counts": {"eligible": len(games), "excluded": 0},
                  "archive_verification": "size_and_sha256"}
        path = self.root / f"export-{self.exports}"
        features.write_export(path, games, report, smoke_test=synthetic)
        return baseline.load_export(path, synthetic=synthetic)

    def replay(self, games):
        return elo.simulate(self.dataset(games))

    def test_equal_ratings_and_known_update(self):
        predictions, outcomes, daily, coverage = self.replay([self.g(1, 1), self.g(2, 2)])
        p = 1 / (1 + 10 ** (-elo.HOME_ADVANTAGE / elo.SCALE))
        delta = elo.K_FACTOR * (1 - p)
        self.assertAlmostEqual(predictions[0]["p_home_elo"], p)
        self.assertAlmostEqual(predictions[1]["home_rating"], elo.START_RATING + delta)
        self.assertAlmostEqual(predictions[1]["away_rating"], elo.START_RATING - delta)
        self.assertAlmostEqual(predictions[1]["p_home_elo"],
                               1 / (1 + 10 ** (-(2*delta + elo.HOME_ADVANTAGE) / elo.SCALE)))
        self.assertEqual(daily[1]["newly_applied_results"], 1)
        self.assertEqual(outcomes[0]["rating_update_applied_on"], "2023-04-02")
        self.assertEqual(coverage["rating_updates_pending_at_last_forecast"], 1)
        self.assertIsNone(outcomes[-1]["rating_delta_home"])

    def test_same_day_games_use_same_frozen_ratings(self):
        a = self.g(1, 1, start=datetime(2023, 4, 1, 13))
        b = self.g(2, 1, start=datetime(2023, 4, 1, 23))
        c = self.g(3, 2)
        ps, _, days, _ = self.replay([b, c, a])
        self.assertEqual(ps[0]["daily_cutoff_utc"], ps[1]["daily_cutoff_utc"])
        self.assertEqual(ps[0]["p_home_elo"], ps[1]["p_home_elo"])
        self.assertEqual(ps[1]["home_results_known"], 0)
        self.assertEqual(ps[2]["home_results_known"], 2)
        self.assertEqual(days[0]["predicted_games"], 2)

    def test_future_and_current_outcomes_cannot_change_earlier_predictions(self):
        games = [self.g(1, 1), self.g(2, 2), self.g(3, 3)]
        p1, _, _, _ = self.replay(games)
        changed = [games[0], {**games[1], "home_runs": 0, "away_runs": 10},
                   {**games[2], "home_runs": 1, "away_runs": 20}]
        p2, _, _, _ = self.replay(changed)
        self.assertEqual(p1[:2], p2[:2])
        self.assertNotEqual(p1[2]["p_home_elo"], p2[2]["p_home_elo"])

    def test_suspended_result_only_updates_after_availability(self):
        games = [self.g(1, 1, end=datetime(2023, 4, 3, 21)),
                 self.g(2, 2), self.g(3, 3), self.g(4, 4)]
        ps, results, _, _ = self.replay(games)
        self.assertEqual([p["home_results_known"] for p in ps], [0, 0, 1, 3])
        self.assertEqual(results[0]["rating_update_applied_on"], "2023-04-04")
        self.assertAlmostEqual(results[0]["rating_delta_home"],
                               elo.K_FACTOR * (1 - ps[0]["p_home_elo"]))

    def test_equal_cutoff_and_between_game_availability_excluded_for_whole_day(self):
        games = [self.g(1, 1, end=datetime(2023, 4, 2, 12)),
                 self.g(2, 2, start=datetime(2023, 4, 2, 13)),
                 self.g(3, 2, start=datetime(2023, 4, 2, 23)), self.g(4, 3)]
        ps, results, _, _ = self.replay(games)
        self.assertEqual([p["home_results_known"] for p in ps], [0, 0, 0, 3])
        self.assertEqual(results[0]["rating_update_applied_on"], "2023-04-03")

    def test_incomplete_completion_proxy_is_not_used(self):
        ps, results, _, coverage = self.replay([
            self.g(1, 1, last_play_complete=False), self.g(2, 2)])
        self.assertEqual(ps[1]["home_rating"], elo.START_RATING)
        self.assertEqual(results[0]["rating_update_eligible"], 0)
        self.assertIsNone(results[0]["rating_delta_home"])
        self.assertEqual(coverage["targets_without_eligible_rating_update"], 1)

    def test_history_without_target_is_counted_not_inferred(self):
        ps, _, _, coverage = self.replay([
            self.g(1, 1, scheduled_start_utc=None), self.g(2, 2)])
        self.assertEqual(len(ps), 1)
        self.assertEqual(ps[0]["home_results_known"], 0)
        self.assertEqual(coverage["history_eligible_without_target"], 1)

    def test_inconsistent_lineage_timestamp_fails(self):
        d = self.dataset([self.g(1, 1), self.g(2, 2)])
        d.lineage[1]["available_after_utc"] = d.lineage[1]["cutoff_utc"]
        with self.assertRaisesRegex(ValueError, "Invalid history availability"):
            elo.simulate(d)

    def test_nonmonotonic_daily_cutoffs_fail_instead_of_leaking(self):
        d = self.dataset([self.g(1, 1, start=datetime(2023, 4, 2, 22)),
                          self.g(2, 2, start=datetime(2023, 4, 2, 18))])
        with self.assertRaisesRegex(ValueError, "increase strictly"):
            elo.simulate(d)

    def test_deterministic_under_shuffled_inputs(self):
        games = [self.g(1, 1), self.g(2, 2), self.g(3, 3)]
        self.assertEqual(self.replay(games), self.replay(list(reversed(games))))

    def test_heldout_and_smoke_data_refused_by_real_loader(self):
        for year in (2025, 2026):
            with self.assertRaisesRegex(ValueError, "reserved"):
                self.dataset([game(1, 1, season=year)], year=year)
        synthetic = self.dataset([self.g(1, 1)], synthetic=True)
        with self.assertRaisesRegex(ValueError, "must not be mixed"):
            elo.write_replay(synthetic, self.root / "real")

    def test_artifact_hashes_coverage_and_no_overwrite(self):
        output = self.root / "smoke"
        report = elo.smoke(output)
        self.assertTrue(report["synthetic_only"])
        self.assertEqual(report["coverage"]["forecast_days"], 84)
        self.assertEqual(report["coverage"]["predicted_games"], 336)
        self.assertEqual(report["coverage"]["rating_updates_applied"], 332)
        self.assertEqual(report["overall"]["elo"]["games"], 336)
        for a in report["artifacts"]:
            self.assertEqual(hashlib.sha256((output/a["filename"]).read_bytes()).hexdigest(), a["sha256"])
        with (output / "predictions.csv").open() as f:
            reader = csv.DictReader(f)
            self.assertNotIn("home_win", reader.fieldnames)
        with self.assertRaisesRegex(ValueError, "exists"):
            elo.smoke(output)

    def test_real_run_uses_audited_artifact_and_blocks_tampering(self):
        self.dataset([self.g(1, 1), self.g(2, 2)])
        dest = self.root / "export-1"
        report = elo.run(dest, self.root / "replay")
        self.assertFalse(report["synthetic_only"])
        self.assertEqual(report["coverage"]["predicted_games"], 2)
        with (dest / "source_revisions.csv").open("a") as f:
            f.write("tampered")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            elo.run(dest, self.root / "bad")


if __name__ == "__main__":
    unittest.main()
