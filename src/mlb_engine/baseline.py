"""Versioned, offline baseline modeling against retrospective feature exports."""
from __future__ import annotations

import csv
import hashlib
import io
import importlib.metadata
import sys
import json
import math
import os
import random
import statistics
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import features

MODEL_SPEC = "team_difference_logistic_v1"
# Preserve both reserved periods for a separate, frozen evaluation workflow.
LAST_DEVELOPMENT_SEASON = 2024
DIFFERENCES = tuple(f"diff_{k}" for k in features.SIDE_FEATURES)
MODEL_COLUMNS = (*DIFFERENCES, *(f"missing_{name}" for name in DIFFERENCES))
PREDICTION_COLUMNS = (*features.META_COLUMNS, "p_home_constant", "p_home_logistic")


@dataclass(frozen=True)
class Dataset:
    year: int
    rows: list[dict]
    provenance: dict
    lineage: dict[int, dict] = field(default_factory=dict)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checked_csv(directory: Path, entry: dict, name: str, columns: tuple) -> list[dict]:
    require(entry.get("filename") == name, f"Unexpected artifact name: expected {name}")
    content = (directory/name).read_bytes()
    require(sha(content) == entry.get("sha256"), f"Artifact SHA-256 mismatch: {name}")
    reader = csv.DictReader(io.StringIO(content.decode("utf-8"), newline=""))
    require(reader.fieldnames == list(columns), f"CSV schema mismatch: {name}")
    rows = list(reader)
    require(len(rows) == entry.get("rows"), f"Artifact row count mismatch: {name}")
    require(all(None not in r and all(v is not None for v in r.values()) for r in rows),
            f"Malformed CSV row: {name}")
    return rows


def parse_cutoff(text: str) -> datetime:
    require(text.endswith("Z"), "Expected UTC cutoff ending in Z")
    return datetime.fromisoformat(text[:-1] + "+00:00")


def parse_feature(text: str) -> float | None:
    if text == "":
        return None
    val = float(text)
    require(math.isfinite(val), "Non-finite numeric feature")
    return val


def load_export(directory: Path, *, synthetic=False, feature_spec=features.SPEC_VERSION) -> Dataset:
    directory = directory.resolve()
    data = (directory/"manifest.json").read_bytes()
    manifest = json.loads(data)
    require(isinstance(manifest, dict), "Expected feature manifest object")
    require(feature_spec in (features.SPEC_VERSION, features.DAILY_SPEC)
            and manifest.get("feature_spec") == feature_spec, "Unsupported feature specification")
    daily = feature_spec == features.DAILY_SPEC
    if daily:
        require(manifest.get("cutoff_policy") == features.DAILY_POLICY, "Daily cutoff policy mismatch")
    require(manifest.get("availability_mode") == "retrospective_proxy_not_point_in_time",
            "Unexpected availability mode")
    require(manifest.get("label") == "home_win", "Unexpected label")
    require(manifest.get("feature_columns") == list(features.FEATURE_COLUMNS), "Feature allowlist mismatch")
    require(manifest.get("identifier_columns") == list(features.META_COLUMNS[:-1]), "Identifier schema mismatch")
    if not synthetic:
        require(manifest.get("smoke_test_only") is False, "Smoke-test exports cannot train or evaluate models")
        require(manifest.get("internal_audit_status") == "queue_reconciled", "Job is not fully reconciled")
        require(manifest.get("archive_verification") == "size_and_sha256", "Full archive hash audit required")
    else:
        require(manifest.get("smoke_test_only") is True, "Synthetic runner requires smoke-test artifacts")
    start, end = date.fromisoformat(manifest["start_date"]), date.fromisoformat(manifest["end_date"])
    year = start.year
    require(start == date(year,1,1) and end == date(year,12,31), "Expected a complete calendar-year scope")
    require(year <= LAST_DEVELOPMENT_SEASON, "2025 and later are reserved for frozen evaluation, not development")
    artifacts = manifest["artifacts"]
    require(isinstance(artifacts,list) and len(artifacts)==2, "Expected two feature artifacts")
    by_name = {a["filename"]: a for a in artifacts}
    require(set(by_name)=={"team_features.csv","source_revisions.csv"}, "Unexpected artifact set")
    source = checked_csv(directory,by_name["source_revisions.csv"],"source_revisions.csv",features.INPUT_COLUMNS)
    rows = checked_csv(directory,by_name["team_features.csv"],"team_features.csv",
                       features.META_COLUMNS+features.FEATURE_COLUMNS)
    counts = manifest["counts"]
    require(len(source)==counts["source_games"] and len(rows)==counts["target_rows"],
            "Manifest count mismatch")
    if not synthetic:
        require(len(source)==manifest["eligible"], "Eligible source game count mismatch")
    lineage = {}
    for r in source:
        gid = int(r["game_pk"])
        require(gid>0 and gid not in lineage, "Duplicate or invalid source gamePk")
        require(int(r["season"])==year and date.fromisoformat(r["official_date"]).year==year,
                "Source revision season mismatch")
        digest = r["payload_sha256"]
        require(len(digest)==64 and all(c in "0123456789abcdef" for c in digest), "Invalid source hash")
        require(r["target_eligible"] in {"0","1"} and r["history_eligible"] in {"0","1"},
                "Invalid source inclusion flag")
        lineage[gid]=r
    daily_cutoffs = {}
    if daily:
        for source_row in lineage.values():
            if source_row["cutoff_utc"]:
                cutoff = parse_cutoff(source_row["cutoff_utc"])
                day = source_row["official_date"]
                daily_cutoffs[day] = min(cutoff, daily_cutoffs.get(day, cutoff))
        ordered = [v for _,v in sorted(daily_cutoffs.items())]
        require(all(a < b for a,b in zip(ordered, ordered[1:])), "Nonmonotonic daily cutoffs")
    parsed, seen = [], set()
    for r in rows:
        gid, home, away = int(r["game_pk"]), int(r["home_team_id"]), int(r["away_team_id"])
        require(gid>0 and gid not in seen and home>0 and away>0 and home!=away, "Invalid or duplicate game identity")
        require(int(r["season"])==year and date.fromisoformat(r["official_date"]).year==year, "Feature row season mismatch")
        require(r["home_win"] in {"0","1"}, "Nonbinary label")
        require(gid in lineage and lineage[gid]["target_eligible"]=="1", "Missing eligible source revision")
        require(r["official_date"]==lineage[gid]["official_date"] and bool(lineage[gid]["cutoff_utc"]),
                "Target/source timestamp mismatch")
        row_cutoff = parse_cutoff(r["cutoff_utc"])
        expected = (daily_cutoffs.get(r["official_date"]) if daily
                    else parse_cutoff(lineage[gid]["cutoff_utc"]))
        require(row_cutoff == expected, "Target/source cutoff mismatch")
        seen.add(gid)
        parsed.append({**{k:r[k] for k in features.META_COLUMNS},
                       "game_pk":gid,"season":year,"home_team_id":home,"away_team_id":away,
                       "home_win":int(r["home_win"]),
                       **{key:parse_feature(r[key]) for key in features.FEATURE_COLUMNS}})
    require(seen=={gid for gid,r in lineage.items() if r["target_eligible"]=="1"},
            "Target rows do not match eligible lineage")
    require(bool(parsed), "Empty feature dataset")
    parsed.sort(key=lambda r:(parse_cutoff(r["cutoff_utc"]),r["game_pk"]))
    return Dataset(year,parsed,{"season":year,"job_name":manifest["job_name"],
                              "manifest_sha256":sha(data),"artifacts":artifacts,"feature_spec":feature_spec,
                              "rows":len(parsed),"source_games":len(source), "synthetic":synthetic,
                              "independent_verification":manifest.get("independent_verification",False)}, lineage)


def split(train: list[Dataset], validation: list[Dataset]) -> tuple[list[dict],list[dict]]:
    require(bool(train) and bool(validation), "Provide at least one training and validation season")
    train_years, val_years = [d.year for d in train], [d.year for d in validation]
    require(len(set(train_years))==len(train_years) and len(set(val_years))==len(val_years),
            "Duplicate season export")
    require(max(train_years)<min(val_years), "Validation seasons must follow all training seasons")
    require(max(val_years)<=LAST_DEVELOPMENT_SEASON, "Reserved holdout season")
    t = sorted((r for d in train for r in d.rows),key=lambda r:(parse_cutoff(r["cutoff_utc"]),r["game_pk"]))
    v = sorted((r for d in validation for r in d.rows),key=lambda r:(parse_cutoff(r["cutoff_utc"]),r["game_pk"]))
    require(bool(t) and bool(v), "Empty training or validation rows")
    require(len({r["game_pk"] for r in t+v})==len(t)+len(v), "Duplicate game across exports")
    require(parse_cutoff(t[-1]["cutoff_utc"])<parse_cutoff(v[0]["cutoff_utc"]),
            "Training data overlap validation cutoffs")
    require({r["home_win"] for r in t}=={0,1}, "Training needs both outcomes")
    return t,v


def differences(row: dict) -> list[float | None]:
    result=[]
    for key in features.SIDE_FEATURES:
        h,a=row[f"home_{key}"],row[f"away_{key}"]
        result.append(None if h is None or a is None else h-a)
    return result


def fill(raw: list[float | None], medians: list[float]) -> list[float]:
    return [m if x is None else x for x,m in zip(raw,medians)] + [float(x is None) for x in raw]


def fit_preprocessing(rows: list[dict]) -> dict:
    raw=[differences(r) for r in rows]
    medians=[float(statistics.median(vals)) if vals else 0.0
             for col in zip(*raw) for vals in [[x for x in col if x is not None]]]
    filled=[fill(r,medians) for r in raw]
    means=[statistics.fmean(col) for col in zip(*filled)]
    scales=[statistics.pstdev(col) or 1.0 for col in zip(*filled)]
    return {"medians":medians,"means":means,"scales":scales}


def transform(row: dict, prep: dict) -> list[float]:
    x=fill(differences(row),prep["medians"])
    return [(value-mean)/scale for value,mean,scale in zip(x,prep["means"],prep["scales"])]


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1/(1+math.exp(-x))
    z=math.exp(x)
    return z/(1+z)


def probability(row: dict, model: dict, *, feature_spec=features.SPEC_VERSION) -> float:
    require(model["model_spec"]==MODEL_SPEC and model["feature_spec"]==feature_spec and feature_spec in (features.SPEC_VERSION, features.DAILY_SPEC),
            "Unsupported model version")
    require(model["model_columns"]==list(MODEL_COLUMNS),"Model feature schema mismatch")
    prep=model["preprocessing"]
    require(len(prep["medians"])==len(DIFFERENCES)
            and len(prep["means"])==len(prep["scales"])==len(model["coefficients"])==len(MODEL_COLUMNS),
            "Model preprocessing or coefficient shape mismatch")
    require(all(math.isfinite(x) for x in [model["intercept"],*model["coefficients"],*prep["medians"],
                                          *prep["means"],*prep["scales"]])
            and all(x>0 for x in prep["scales"]), "Invalid model parameters")
    return sigmoid(model["intercept"] + math.fsum(
        a*b for a,b in zip(model["coefficients"],transform(row,prep))))


def fit_model(rows: list[dict], *, feature_spec=features.SPEC_VERSION) -> dict:
    try:
        import sklearn
        from sklearn.linear_model import LogisticRegression
        from sklearn.exceptions import ConvergenceWarning
    except ImportError as exc:
        raise RuntimeError("Install the optional model extra: python -m pip install -e '.[model]'") from exc
    import warnings
    pre=fit_preprocessing(rows)
    xs=[transform(r,pre) for r in rows]
    ys=[r["home_win"] for r in rows]
    # Fixed first-generation baseline, no search on validation data.
    with warnings.catch_warnings():
        warnings.simplefilter("error", ConvergenceWarning)
        estimator=LogisticRegression(C=1.0, solver="lbfgs", max_iter=1000, random_state=0)
        estimator.fit(xs,ys)
    return {"model_spec":MODEL_SPEC,"feature_spec":feature_spec,
            "model_columns":list(MODEL_COLUMNS),"preprocessing":pre,
            "intercept":float(estimator.intercept_[0]),"coefficients":estimator.coef_[0].tolist(),
            "constant_home_win_rate":statistics.fmean(ys),"sklearn_version":sklearn.__version__,
            "runtime_versions":{"python":sys.version.split()[0],
                                "numpy":importlib.metadata.version("numpy"),
                                "scipy":importlib.metadata.version("scipy")},
            "configuration":{"C":1.0,"solver":"lbfgs","max_iter":1000,"random_state":0},
            "availability_mode":"retrospective_proxy_not_point_in_time"}


def metric_summary(ys: list[int], ps: list[float]) -> dict:
    require(bool(ys) and len(ys)==len(ps),"Invalid metric arrays")
    require(all(y in (0,1) for y in ys) and all(0<=p<=1 and math.isfinite(p) for p in ps),"Invalid probabilities or labels")
    n=len(ys)
    clipped=[min(1-1e-15,max(1e-15,p)) for p in ps]
    buckets=[]
    for i in range(10):
        pairs=[(y,p) for y,p in zip(ys,ps) if min(9,int(p*10))==i]
        if pairs:
            buckets.append({"lower":i/10,"upper":(i+1)/10,"games":len(pairs),
                            "mean_probability":statistics.fmean(p for _,p in pairs),
                            "observed_home_win_rate":statistics.fmean(y for y,_ in pairs)})
    return {"games":n,"log_loss":statistics.fmean(-y*math.log(p)-(1-y)*math.log1p(-p) for y,p in zip(ys,clipped)),
            "brier_score":statistics.fmean((p-y)**2 for y,p in zip(ys,ps)),
            "accuracy":statistics.fmean((p>=0.5)==bool(y) for y,p in zip(ys,ps)),
            "mean_predicted_home_win_rate":statistics.fmean(ps),"observed_home_win_rate":statistics.fmean(ys),
            "calibration_buckets":buckets}


def paired_report(rows: list[dict]) -> dict:
    y=[r["home_win"] for r in rows]
    a=metric_summary(y,[r["p_home_constant"] for r in rows])
    b=metric_summary(y,[r["p_home_logistic"] for r in rows])
    return {"constant":a,"logistic":b,
            "log_loss_improvement":a["log_loss"]-b["log_loss"],
            "brier_improvement":a["brier_score"]-b["brier_score"]}


def train_and_validate(train: list[Dataset], validation: list[Dataset], destination: Path, *, synthetic=False) -> dict:
    t,v=split(train,validation)
    require(all(d.provenance.get("synthetic",False) == synthetic for d in train+validation),
            "Synthetic and historical datasets must not be mixed")
    model=fit_model(t)
    model.update(synthetic_only=synthetic,training_seasons=sorted(d.year for d in train))
    predictions=[{**{k:r[k] for k in features.META_COLUMNS},
                  "p_home_constant":model["constant_home_win_rate"],"p_home_logistic":probability(r,model)} for r in v]
    report={"model_spec":MODEL_SPEC,"feature_spec":features.SPEC_VERSION,
            "synthetic_only":synthetic,"development_only":True,
            "availability_mode":model["availability_mode"],
            "reserved_evaluation_seasons":[2025,2026],
            "training_games":len(t),"validation_games":len(v),
            "training_inputs":[d.provenance for d in sorted(train,key=lambda d:d.year)],
            "validation_inputs":[d.provenance for d in sorted(validation,key=lambda d:d.year)],
            "overall":paired_report(predictions),
            "by_validation_season":{str(d.year):paired_report([r for r in predictions if r["season"]==d.year])
                                    for d in validation},
            "limitations":["Retrospective availability proxies, not verified historical publications.",
                           "Development validation only; no final holdout or prospective evaluation.",
                           "No sportsbook data or market-edge inference.",
                           "Synthetic outcomes are not MLB results." if synthetic else
                           "Independent source verification may be outstanding."]}
    dest=destination.resolve()
    require(not dest.exists(),"Output directory already exists; choose a new directory")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mlb-baseline-",dir=dest.parent) as tmp:
        stage=Path(tmp)/"export";stage.mkdir()
        model_data=(json.dumps(model,indent=2,allow_nan=False)+"\n").encode()
        (stage/"model.json").write_bytes(model_data)
        pred=features.write_csv(stage/"validation_predictions.csv",PREDICTION_COLUMNS,predictions)
        report["artifacts"]=[{"filename":"model.json","sha256":sha(model_data)},pred]
        (stage/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False)+"\n",encoding="utf-8")
        require(not dest.exists(),"Output directory already exists")
        os.rename(stage,dest)
    return {"output_dir":str(dest),**report}


def run(train_dirs: list[Path], validation_dirs: list[Path], output: Path) -> dict:
    return train_and_validate([load_export(p) for p in train_dirs],
                              [load_export(p) for p in validation_dirs],output)


def synthetic_games(year: int, seed: int = 2027) -> list[dict]:
    """Artificial score generator for a deterministic code-path test, not research evidence."""
    rng=random.Random(seed+year)
    games=[]
    teams=list(range(1,9))
    for day in range(84):
        official=date(year,4,1)+timedelta(days=day)
        order=teams[:];rng.shuffle(order)
        for i in range(4):
            home,away=order[2*i:2*i+2]
            start=datetime.combine(official,datetime.min.time())+timedelta(hours=18+i%2)
            end=start+timedelta(hours=3)
            home_runs=max(0,round(rng.gauss(4.3+0.25*(home-away)+0.25,2.3)))
            away_runs=max(0,round(rng.gauss(4.3+0.25*(away-home),2.3)))
            if home_runs==away_runs:
                if rng.random()<0.53: home_runs+=1
                else: away_runs+=1
            gid=year*10000+day*4+i+1
            g={"game_pk":gid,"season":year,"official_date":official,
               "scheduled_start_utc":start,"first_play_utc":start,"last_play_utc":end,
               "max_end_utc":end,"last_play_complete":True,"payload_sha256":sha(str(gid).encode()),
               "home_team_id":home,"away_team_id":away,"home_runs":home_runs,"away_runs":away_runs}
            for side,runs in (("home",home_runs),("away",away_runs)):
                g.update({f"{side}_hits":max(runs,round(rng.gauss(7+runs*0.4,2))),
                          f"{side}_home_runs":min(runs,max(0,round(rng.gauss(1+runs*0.1,0.9)))),
                          f"{side}_walks":max(0,round(rng.gauss(3,1.5))),
                          f"{side}_strikeouts":max(0,round(rng.gauss(8,2)))})
            games.append(g)
    return games


def smoke(output: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="mlb-synthetic-") as tmp:
        datasets=[]
        for year in (2022,2023):
            games=synthetic_games(year)
            report={"job_name":f"synthetic-{year}","start_date":f"{year}-01-01","end_date":f"{year}-12-31",
                    "status":"incomplete","counts":{"eligible":len(games),"excluded":0},
                    "archive_verification":"synthetic_not_verified"}
            path=Path(tmp)/str(year)
            features.write_export(path,games,report,smoke_test=True)
            dataset=load_export(path,synthetic=True)
            datasets.append(dataset)
        return train_and_validate(datasets[:1],datasets[1:],output,synthetic=True)
