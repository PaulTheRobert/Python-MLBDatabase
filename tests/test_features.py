import csv
import hashlib
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from mlb_engine import features


def game(gid, day, *, home=1, away=2, runs=(5,3), end=None, start=None, season=2026, **extra):
    d = date(season, 4, day)
    start = start or datetime(season,4,day,18)
    end = end or start + timedelta(hours=3)
    g = {"game_pk":gid, "season":season, "official_date":d,
         "scheduled_start_utc":start, "first_play_utc":start, "last_play_utc":end,
         "max_end_utc":end, "last_play_complete":True, "payload_sha256":str(gid).zfill(64),
         "home_team_id":home, "away_team_id":away, "home_runs":runs[0], "away_runs":runs[1]}
    for side in ("home","away"):
        g.update({f"{side}_hits":8,f"{side}_home_runs":1,f"{side}_walks":3,f"{side}_strikeouts":7})
    g.update(extra)
    return g


def by_id(games):
    rows, _, _ = features.build(games)
    return {row["game_pk"]:row for row in rows}


class FeatureTests(unittest.TestCase):
    def test_current_game_outcome_and_boxscore_cannot_change_features(self):
        prior = game(1,1)
        target = game(2,2)
        rows = by_id([prior,target])
        changed = {**target,"home_runs":0,"away_runs":10,"home_hits":0}
        r2 = by_id([prior,changed])[2]
        self.assertNotEqual(rows[2]["home_win"],r2["home_win"])
        self.assertEqual({k:rows[2][k] for k in features.FEATURE_COLUMNS},
                         {k:r2[k] for k in features.FEATURE_COLUMNS})
        self.assertEqual(r2["home_last5_runs_for_per_game"],5)

    def test_future_and_same_day_excluded_even_second_doubleheader(self):
        first = game(1,1)
        second = game(2,1,start=datetime(2026,4,1,23),end=datetime(2026,4,2,2))
        target = game(3,2)
        future = game(4,3,runs=(20,1))
        rows = by_id([future,target,second,first])
        self.assertEqual(rows[2]["home_prior_games"],0)
        self.assertEqual(rows[3]["home_prior_games"],2)
        self.assertEqual(rows[3]["home_last5_runs_for_per_game"],5)

    def test_suspended_game_not_available_until_after_actual_completion(self):
        suspended = game(1,1,end=datetime(2026,4,3,21),runs=(12,2))
        earlier = game(2,2,runs=(4,3))
        later = game(3,4)
        rows = by_id([suspended,earlier,later])
        self.assertEqual(rows[2]["home_prior_games"],0)
        self.assertEqual(rows[3]["home_prior_games"],2)
        self.assertEqual(rows[3]["home_last5_runs_for_per_game"],8)

    def test_delay_boundary_and_earlier_actual_start(self):
        prior = game(1,1,end=datetime(2026,4,2,17))
        target = game(2,2,scheduled_start_utc=datetime(2026,4,2,20))
        r=by_id([prior,target])[2]
        self.assertEqual(r["home_prior_games"],0)  # availability exactly cutoff
        self.assertEqual(r["cutoff_utc"],"2026-04-02T18:00:00.000000Z")

    def test_terminal_missing_excludes_history_not_target(self):
        earlier = game(1,1,last_play_utc=None)
        incomplete = game(2,2,last_play_complete=None)
        target = game(3,3)
        rows, inputs, counts=features.build([earlier,incomplete,target])
        self.assertEqual(len(rows),3)
        self.assertEqual(counts["missing_completion_proxy"],2)
        self.assertEqual(rows[-1]["home_prior_games"],0)
        self.assertEqual(inputs[0]["history_eligible"],0)

    def test_max_end_later_than_terminal_delays_availability(self):
        prior=game(1,1,max_end_utc=datetime(2026,4,2,22))
        target=game(2,2)
        self.assertEqual(by_id([prior,target])[2]["home_prior_games"],0)

    def test_missing_initial_time_excludes_target_and_history(self):
        games=[game(1,1,first_play_utc=None),game(2,2)]
        rows, inputs, counts=features.build(games)
        self.assertEqual([r["game_pk"] for r in rows],[2])
        self.assertEqual(counts["missing_cutoff"],1)
        self.assertEqual(rows[0]["home_prior_games"],0)

    def test_ties_excluded_from_binary_label_and_history(self):
        rows, inputs, counts=features.build([game(1,1,runs=(2,2)),game(2,2)])
        self.assertEqual(counts["tied_games"],1)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["home_prior_games"],0)

    def test_team_side_changes_do_not_reset_history(self):
        prior=game(1,1,home=2,away=1,runs=(2,9))
        target=game(2,2,home=1,away=3)
        r=by_id([prior,target])[2]
        self.assertEqual(r["home_prior_win_pct"],1)
        self.assertEqual(r["home_last5_runs_for_per_game"],9)
        self.assertEqual(r["away_prior_games"],0)

    def test_season_reset_and_null_stats(self):
        prior=game(1,1,season=2025)
        current=game(2,1,home_hits=None)
        target=game(3,2)
        r=by_id([prior,current,target])[3]
        self.assertEqual(r["home_prior_games"],1)
        self.assertIsNone(r["home_last5_hits_per_game"])
        self.assertEqual(r["away_last5_hits_per_game"],8)

    def test_rolling_window_counts_and_order(self):
        games=[game(i,i,runs=(i+1,1)) for i in range(1,12)]
        r=by_id(games)[11]
        self.assertEqual(r["home_prior_games"],10)
        self.assertEqual(r["home_last5_games"],5)
        self.assertEqual(r["home_last5_runs_for_per_game"],9)
        self.assertEqual(r["home_last10_runs_for_per_game"],6.5)
        self.assertEqual(r["home_last20_games"],10)

    def test_duplicate_game_rejected(self):
        with self.assertRaisesRegex(ValueError,"Duplicate"):
            features.build([game(1,1),game(1,1)])

    def report(self, status="incomplete", game_type="R"):
        return {"job_name":"season-test","start_date":"2026-01-01","end_date":"2026-12-31",
                "game_type":game_type,"status":status,
                "counts":{"eligible":3,"excluded":1,"current_boxscores":2},
                "archive_verification":"size_only"}

    def test_incomplete_export_requires_explicit_flag_and_error_is_blocking(self):
        with patch("mlb_engine.quality.audit",return_value=self.report()), patch("mlb_engine.db.connect") as c:
            with self.assertRaisesRegex(ValueError,"fully reconciled"):
                features.export("test",Path("."),Path("not-created"))
            c.assert_not_called()
        with patch("mlb_engine.quality.audit",return_value=self.report("error")):
            with self.assertRaisesRegex(ValueError,"integrity"):
                features.export("test",Path("."),Path("not-created"),allow_incomplete=True)

    def test_export_manifest_lineage_hashes_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            dest=Path(directory)/"new-export"
            report=features.write_export(dest,[game(1,1),game(2,2)],self.report(),smoke_test=True)
            manifest=json.loads((dest/"manifest.json").read_text())
            self.assertTrue(manifest["smoke_test_only"])
            self.assertEqual(manifest["availability_mode"],"retrospective_proxy_not_point_in_time")
            self.assertNotIn("home_win",manifest["feature_columns"])
            self.assertEqual(report["counts"]["target_rows"],2)
            for artifact in manifest["artifacts"]:
                self.assertEqual(artifact["sha256"],hashlib.sha256((dest/artifact["filename"]).read_bytes()).hexdigest())
            with (dest/"team_features.csv").open(newline="") as f:
                rows=list(csv.DictReader(f))
            self.assertEqual(rows[0]["home_prior_win_pct"],"")
            self.assertEqual(rows[1]["home_last5_runs_for_per_game"],"5.0")
            with self.assertRaisesRegex(ValueError,"already exists"):
                features.write_export(dest,[game(1,1)],self.report(),smoke_test=True)


if __name__ == "__main__":
    unittest.main()
