import csv
import hashlib
import importlib.util
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from mlb_engine import baseline, elo, evaluation, features
from test_features import game

HAS_SKLEARN = importlib.util.find_spec("sklearn") is not None


class UnifiedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.seq = 0

    def export(self, games, *, season=2023, daily=True, synthetic=False):
        self.seq += 1
        path = self.root / str(self.seq)
        report = {"job_name":f"season-{season}", "start_date":f"{season}-01-01",
                  "end_date":f"{season}-12-31", "status":"queue_reconciled",
                  "counts":{"eligible":len(games),"excluded":0}, "archive_verification":"size_and_sha256"}
        features.write_export(path,games,report,smoke_test=synthetic,daily_cutoff=daily)
        return path

    def load(self, path, **kwargs):
        return baseline.load_export(path, feature_spec=features.DAILY_SPEC, **kwargs)

    def g(self, gid, day, **kwargs):
        return game(gid, day, season=2023, **kwargs)

    def test_common_cutoff_excludes_a_prior_result_available_between_games(self):
        games = [self.g(1,1,end=datetime(2023,4,2,17)),
                 self.g(2,2,start=datetime(2023,4,2,16)),
                 self.g(3,2,start=datetime(2023,4,2,23)),
                 self.g(4,3)]
        old,_,_ = features.build(games)
        new,_,_ = features.build(games, daily_cutoff=True)
        self.assertEqual(old[2]["home_prior_games"],1)
        self.assertEqual(new[2]["home_prior_games"],0)
        self.assertEqual(new[1]["cutoff_utc"], new[2]["cutoff_utc"])
        d = self.load(self.export(games))
        forecasts,_,_,_ = elo.simulate(d)
        self.assertEqual([r["cutoff_utc"] for r in d.rows],
                         [p["daily_cutoff_utc"] for p in forecasts])
        self.assertEqual(forecasts[2]["target_cutoff_utc"],"2023-04-02T23:00:00.000000Z")
        self.assertEqual(forecasts[2]["home_results_known"],0)

    def test_cutoff_includes_tied_source_game_not_used_for_labels(self):
        games = [self.g(1,1,runs=(1,1),start=datetime(2023,4,1,14)),
                 self.g(2,1,start=datetime(2023,4,1,22))]
        d = self.load(self.export(games))
        forecasts,_,_,_ = elo.simulate(d)
        self.assertEqual(len(d.rows),1)
        self.assertEqual(forecasts[0]["daily_cutoff_utc"],"2023-04-01T14:00:00.000000Z")
        self.assertEqual(forecasts[0]["target_cutoff_utc"],"2023-04-01T22:00:00.000000Z")

    def test_v1_export_cannot_enter_unified_evaluation(self):
        path = self.export([self.g(1,1)], daily=False)
        with self.assertRaisesRegex(ValueError,"Unsupported feature"):
            self.load(path)
        self.assertEqual(len(baseline.load_export(path).rows),1)

    def test_daily_cutoff_tampering_even_with_rehashed_csv_is_rejected(self):
        path = self.export([self.g(1,1),self.g(2,1,start=datetime(2023,4,1,23))])
        f = path/"team_features.csv"
        with f.open() as stream:
            rows = list(csv.DictReader(stream))
        rows[1]["cutoff_utc"] = "2023-04-01T23:00:00.000000Z"
        with f.open("w",newline="") as stream:
            writer=csv.DictWriter(stream,fieldnames=list(rows[0]))
            writer.writeheader(); writer.writerows(rows)
        m = json.loads((path/"manifest.json").read_text())
        m["artifacts"][0]["sha256"]=hashlib.sha256(f.read_bytes()).hexdigest()
        (path/"manifest.json").write_text(json.dumps(m))
        with self.assertRaisesRegex(ValueError,"cutoff mismatch"):
            self.load(path)

    def test_nonmonotonic_daily_source_dates_rejected(self):
        with self.assertRaisesRegex(ValueError,"increase strictly"):
            self.export([self.g(1,1,start=datetime(2023,4,2,22)),
                         self.g(2,2,start=datetime(2023,4,2,18))])

    def test_holdouts_remain_reserved(self):
        for year in (2025,2026):
            path=self.export([game(1,1,season=year)],season=year)
            with self.assertRaisesRegex(ValueError,"reserved"):
                self.load(path)

    def test_training_labels_unavailable_at_first_validation_cutoff_excluded(self):
        train=self.load(self.export([game(1,1,season=2022),game(2,2,season=2022,runs=(1,3)),
                                     game(3,3,season=2022,last_play_complete=False),
                                     game(4,4,season=2022,end=datetime(2023,4,1,17))],season=2022))
        val=self.load(self.export([self.g(5,1)]))
        rows,counts=evaluation.prepare_training([train],[val])
        self.assertEqual([r["game_pk"] for r in rows],[1,2])
        self.assertEqual(counts["excluded_unavailable_training_labels"],2)

    def test_metrics_reject_unpaired_outcomes(self):
        with self.assertRaisesRegex(ValueError,"paired"):
            evaluation.metrics([{"game_pk":1}], [{"game_pk":2,"home_win":0}])

    @unittest.skipUnless(HAS_SKLEARN,"Install optional model extra")
    def test_end_to_end_and_artifact_digests(self):
        out=self.root/"smoke"
        report=evaluation.smoke(out)
        self.assertTrue(report["synthetic_only"])
        self.assertEqual(report["training"]["eligible_training_targets"],336)
        self.assertEqual(report["validation_games"],336)
        self.assertEqual({v["games"] for v in report["overall"]["models"].values()},{336})
        self.assertEqual(set(report["overall"]["models"]),{"constant","elo","logistic"})
        self.assertEqual(report["reserved_evaluation_seasons"],[2025,2026])
        for a in report["artifacts"]:
            self.assertEqual(hashlib.sha256((out/a["filename"]).read_bytes()).hexdigest(),a["sha256"])
        with (out/"predictions.csv").open() as f:
            self.assertNotIn("home_win",csv.DictReader(f).fieldnames)
        with self.assertRaisesRegex(ValueError,"exists"):
            evaluation.smoke(out)

    @unittest.skipUnless(HAS_SKLEARN,"Install optional model extra")
    def test_future_validation_outcome_does_not_change_earlier_predictions_or_weights(self):
        train=self.load(self.export([game(1,1,season=2022),game(2,2,season=2022,runs=(1,3)),
                                     game(3,3,season=2022)],season=2022))
        games=[self.g(4,1),self.g(5,2),self.g(6,3)]
        va=self.load(self.export(games))
        vb=self.load(self.export([*games[:2],{**games[2],"home_runs":0,"away_runs":30}]))
        a,b=self.root/"a",self.root/"b"
        evaluation.compare([train],[va],a)
        evaluation.compare([train],[vb],b)
        self.assertEqual((a/"model.json").read_bytes(),(b/"model.json").read_bytes())
        with (a/"predictions.csv").open() as fa,(b/"predictions.csv").open() as fb:
            self.assertEqual(list(csv.DictReader(fa))[:2],list(csv.DictReader(fb))[:2])


if __name__=="__main__":
    unittest.main()
