import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mlb_engine import quality
from mlb_engine.cli import main


class QualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = b"synthetic archive"
        (self.root / "game.json").write_bytes(self.data)
        self.digest = hashlib.sha256(self.data).hexdigest()

    def row(self, gid=1, **updates):
        r = dict(game_pk=gid, queue_status="loaded", is_eligible=True,
                 expected_game_type="R", checkpoint_hash=self.digest,
                 canonical_pk=gid, canonical_game_type="R", current_hash=self.digest,
                 relative_path="game.json", size_bytes=len(self.data),
                 play_count=70, pitch_count=300, checkpoint_load_exists=1,
                 current_load_counts_match=1, boxscore_pk=gid, team_count=2,
                 player_count=60, venue_count=1, batter_count=20, pitcher_count=10,
                 matching_team_scores=2)
        r.update({f"{m}_present": 200 for m in quality.MEASURES})
        r.update({f"{table}_count": r[count] for table, count in quality.BOXCOUNTS})
        r.update(updates)
        return r

    def report(self, *rows, **kwargs):
        return quality.summarize(list(rows), self.root, **kwargs)

    def codes(self, report):
        return {x["code"] for x in report["issues"]}

    def test_complete_job_with_hash_and_measurement_coverage(self):
        r = self.report(self.row(), verify_hashes=True)
        self.assertEqual(r["status"], "queue_reconciled")
        self.assertEqual(quality.exit_code(r), 0)
        self.assertEqual(r["counts"]["current_boxscores"], 1)
        self.assertEqual(r["counts"]["archive_files_verified"], 1)
        self.assertEqual(r["pitch_measurements"]["spin_rate"]["missing"], 100)
        self.assertEqual(r["archive_verification"], "size_and_sha256")

    def test_pending_and_boxscore_gap_is_incomplete(self):
        r = self.report(self.row(1, queue_status="pending", canonical_pk=None),
                        self.row(2, boxscore_pk=None))
        self.assertEqual(r["status"], "incomplete")
        self.assertEqual(quality.exit_code(r), 2)
        self.assertIn("pending_checkpoint", self.codes(r))
        self.assertIn("current_boxscore_missing", self.codes(r))
        self.assertEqual(r["affected_games"]["incomplete"], 2)

    def test_missing_canonical_completed_checkpoint_is_error(self):
        r = self.report(self.row(canonical_pk=None, checkpoint_load_exists=0))
        self.assertEqual(quality.exit_code(r), 1)
        self.assertIn("completed_checkpoint_missing_game", self.codes(r))
        self.assertIn("checkpoint_without_successful_load", self.codes(r))

    def test_failed_checkpoint_precedes_incompleteness(self):
        r = self.report(self.row(1, queue_status="failed", canonical_pk=None),
                        self.row(2, queue_status="pending", canonical_pk=None))
        self.assertEqual(r["status"], "error")
        self.assertEqual(r["counts"]["failed"], 1)

    def test_count_score_and_type_disagreements(self):
        r = self.report(self.row(current_load_counts_match=0, BatterBoxscore_count=19,
                                 matching_team_scores=1, canonical_game_type="S"))
        self.assertTrue({"current_load_count_mismatch", "BatterBoxscore_count_mismatch",
                         "team_boxscore_score_mismatch", "canonical_game_type_mismatch"}.issubset(self.codes(r)))
        self.assertEqual(r["affected_games"]["error"], 1)

    def test_new_official_revision_is_not_checkpoint_corruption(self):
        r = self.report(self.row(checkpoint_hash="b"*64))
        self.assertEqual(r["status"], "queue_reconciled")
        self.assertEqual(r["counts"]["checkpoint_revision_changed"], 1)

    def test_size_check_and_optional_same_size_hash_failure(self):
        (self.root / "game.json").write_bytes(b"x"*len(self.data))
        self.assertEqual(self.report(self.row())["status"], "queue_reconciled")
        r = self.report(self.row(), verify_hashes=True)
        self.assertIn("archive_hash_mismatch_or_unreadable", self.codes(r))
        (self.root / "game.json").write_bytes(b"short")
        self.assertIn("archive_size_mismatch", self.codes(self.report(self.row())))

    def test_archive_path_traversal_missing_file_and_manifest(self):
        r = self.report(self.row(1, relative_path="../other"),
                        self.row(2, relative_path="missing.json"),
                        self.row(3, relative_path=None))
        self.assertTrue({"archive_path_outside_root", "archive_file_missing",
                         "archive_manifest_missing"}.issubset(self.codes(r)))

    def test_excluded_visible_and_empty_scope_not_ready(self):
        excluded = self.row(2, is_eligible=False, queue_status="excluded")
        r = self.report(self.row(), excluded)
        self.assertEqual(r["status"], "queue_reconciled")
        self.assertIn("excluded_schedule_entry_review", self.codes(r))
        self.assertEqual(r["counts"]["excluded"], 1)
        self.assertEqual(self.report(excluded)["status"], "incomplete")
        self.assertEqual(self.report()["status"], "incomplete")

    def test_example_ids_are_bounded_but_issue_counts_complete(self):
        r = self.report(*[self.row(gid, queue_status="pending", canonical_pk=None)
                          for gid in range(1, 6)], sample_limit=2)
        i = next(i for i in r["issues"] if i["code"] == "canonical_game_missing")
        self.assertEqual(i["count"], 5)
        self.assertEqual(len(i["sample_game_pks"]), 2)

    def test_cli_uses_nonzero_exit_on_incomplete(self):
        with patch("mlb_engine.quality.audit", return_value={"status":"incomplete"}) as run:
            self.assertEqual(main(["--raw-dir", str(self.root), "audit-backfill", "--job", "test",
                                   "--verify-hashes", "--sample-limit","3"]), 2)
            run.assert_called_once_with("test", self.root, verify_hashes=True, sample_limit=3)


if __name__ == "__main__":
    unittest.main()
