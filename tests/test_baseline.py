import hashlib
import importlib.util
import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mlb_engine import baseline, features
from test_features import game

HAS_SKLEARN=importlib.util.find_spec("sklearn") is not None


def row(gid, season, label=1, value=1.0, missing=False):
    data={"game_pk":gid,"season":season,"official_date":f"{season}-04-01",
          "cutoff_utc":f"{season}-04-01T18:00:00.000000Z","home_team_id":1,"away_team_id":2,"home_win":label}
    data.update({k:(None if missing else value) if k.startswith("home_") else 0.0
                 for k in features.FEATURE_COLUMNS})
    return data


def dataset(season, *rows, synthetic=False):
    return baseline.Dataset(season,list(rows),{"season":season,"synthetic":synthetic})


class BaselineTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)

    def export(self, year=2022, smoke=False):
        dest=self.root/str(year)
        games=[game(year*100+1,1,season=year),game(year*100+2,2,season=year,runs=(1,3))]
        report={"job_name":f"season-{year}","start_date":f"{year}-01-01","end_date":f"{year}-12-31",
                "status":"queue_reconciled","counts":{"eligible":2,"excluded":0},
                "archive_verification":"size_and_sha256"}
        return dest,features.write_export(dest,games,report,smoke_test=smoke)

    def test_valid_feature_artifact_and_schema(self):
        folder,_=self.export()
        d=baseline.load_export(folder)
        self.assertEqual(d.year,2022)
        self.assertEqual(len(d.rows),2)
        self.assertIsNone(d.rows[0]["home_prior_win_pct"])
        self.assertEqual(d.rows[1]["home_win"],0)
        self.assertFalse(d.provenance["synthetic"])

    def test_smoke_export_rejected_for_training(self):
        folder,_=self.export(smoke=True)
        with self.assertRaisesRegex(ValueError,"Smoke-test"):
            baseline.load_export(folder)
        self.assertTrue(baseline.load_export(folder,synthetic=True).provenance["synthetic"])

    def test_2025_and_2026_holdouts_barred_from_development(self):
        for year in (2025,2026):
            folder,_=self.export(year)
            with self.assertRaisesRegex(ValueError,"reserved"):
                baseline.load_export(folder)

    def test_artifact_hash_tampering_fails(self):
        folder,_=self.export()
        with (folder/"team_features.csv").open("a") as f:
            f.write("tampered")
        with self.assertRaisesRegex(ValueError,"SHA-256"):
            baseline.load_export(folder)

    def test_lineage_hash_tampering_fails(self):
        folder,_=self.export()
        (folder/"source_revisions.csv").write_text("changed")
        with self.assertRaisesRegex(ValueError,"SHA-256"):
            baseline.load_export(folder)

    def test_label_cannot_be_promoted_to_predictor(self):
        folder,manifest=self.export()
        manifest["feature_columns"].append("home_win")
        (folder/"manifest.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError,"allowlist"):
            baseline.load_export(folder)

    def test_full_archive_audit_required(self):
        folder,m=self.export()
        m["archive_verification"]="size_only"
        (folder/"manifest.json").write_text(json.dumps(m))
        with self.assertRaisesRegex(ValueError,"hash audit"):
            baseline.load_export(folder)

    def test_temporal_split_rejects_overlap_and_duplicates(self):
        tr=dataset(2022,row(1,2022,1),row(2,2022,0))
        va=dataset(2023,row(3,2023))
        self.assertEqual([len(x) for x in baseline.split([tr],[va])],[2,1])
        with self.assertRaisesRegex(ValueError,"follow"):
            baseline.split([va],[tr])
        with self.assertRaisesRegex(ValueError,"Duplicate season"):
            baseline.split([tr,tr],[va])
        with self.assertRaisesRegex(ValueError,"Duplicate game"):
            baseline.split([tr],[dataset(2023,row(1,2023))])

    def test_preprocessor_training_only_and_null_indicators(self):
        t=[row(1,2022,value=2),row(2,2022,value=4),row(3,2022,missing=True)]
        prep=baseline.fit_preprocessing(t)
        self.assertEqual(prep["medians"],[3.0]*len(features.SIDE_FEATURES))
        before=json.dumps(prep)
        baseline.transform(row(4,2023,value=1e6),prep)
        self.assertEqual(json.dumps(prep),before)
        filled=baseline.fill(baseline.differences(t[-1]),prep["medians"])
        self.assertEqual(filled[len(features.SIDE_FEATURES):],[1.0]*len(features.SIDE_FEATURES))

    def test_metrics_known_and_boundary_probabilities(self):
        result=baseline.metric_summary([1,0],[0.75,0.25])
        self.assertAlmostEqual(result["log_loss"],-math.log(0.75))
        self.assertAlmostEqual(result["brier_score"],0.0625)
        self.assertEqual(result["accuracy"],1)
        self.assertEqual(sum(x["games"] for x in result["calibration_buckets"]),2)
        self.assertTrue(math.isfinite(baseline.metric_summary([1,0],[0,1])["log_loss"]))

    def test_nonfinite_features_rejected(self):
        for value in ("nan","inf","-inf"):
            with self.assertRaisesRegex(ValueError,"Non-finite"):
                baseline.parse_feature(value)

    def test_synthetic_and_real_provenance_must_not_mix(self):
        tr=dataset(2022,row(1,2022),row(2,2022,label=0),synthetic=True)
        va=dataset(2023,row(3,2023))
        with self.assertRaisesRegex(ValueError,"must not be mixed"):
            baseline.train_and_validate([tr],[va],self.root/"bad")

    @unittest.skipUnless(HAS_SKLEARN,"Install optional model extra")
    def test_portable_probabilities_match_sklearn(self):
        from sklearn.linear_model import LogisticRegression
        rows=[row(1,2022,1,4),row(2,2022,0,-2),row(3,2022,1,1),row(4,2022,0,0,True)]
        model=baseline.fit_model(rows)
        prep=model["preprocessing"]
        estimator=LogisticRegression(C=1.0,solver="lbfgs",max_iter=1000,random_state=0)
        estimator.fit([baseline.transform(r,prep) for r in rows],[r["home_win"] for r in rows])
        for r in rows+[row(5,2023,1,100)]:
            expected=estimator.predict_proba([baseline.transform(r,prep)])[0,1]
            self.assertAlmostEqual(baseline.probability(r,model),expected,places=12)

    @unittest.skipUnless(HAS_SKLEARN,"Install optional model extra")
    def test_end_to_end_smoke_artifacts_and_no_overwrite(self):
        output=self.root/"synthetic"
        result=baseline.smoke(output)
        self.assertTrue(result["synthetic_only"])
        self.assertEqual(result["training_games"],336)
        self.assertEqual(result["validation_games"],336)
        self.assertEqual(result["reserved_evaluation_seasons"],[2025,2026])
        self.assertEqual(result["overall"]["logistic"]["games"],336)
        model=json.loads((output/"model.json").read_text())
        self.assertTrue(model["synthetic_only"])
        for a in result["artifacts"]:
            self.assertEqual(a["sha256"],hashlib.sha256((output/a["filename"]).read_bytes()).hexdigest())
        self.assertNotIn("home_win",model["model_columns"])
        with self.assertRaisesRegex(ValueError,"exists"):
            baseline.smoke(output)


if __name__=="__main__":
    unittest.main()
