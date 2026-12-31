"""Conservative, development-only identity joins; never select a betting quote."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import tempfile
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from . import db, market_import as odds, quality
from .raw import SnapshotStore

SPEC = "market_game_identity_v1"
CATALOG_SPEC = "market_game_catalog_v1"
FIRST_YEAR = 2021
LAST_YEAR = odds.LAST_DEVELOPMENT_YEAR
START_TOLERANCE_SECONDS = 60 * 60
GAME_COLUMNS = ("game_pk", "season", "game_type", "official_date", "scheduled_start_utc",
                "home_team_id", "away_team_id", "payload_sha256")
MATCH_COLUMNS = ("provider", "source_sha256", "event_ordinal", "provider_event_id", "source_locator",
                 "provider_game_date", "provider_start_utc", "home_team", "away_team", "home_team_id",
                 "away_team_id", "quote_count", "initial_status", "status", "candidate_game_pks",
                 "provisional_game_pk", "game_pk", "game_payload_sha256", "start_delta_seconds",
                 "matched_source_event_count")
# Only explicit whole-name aliases. No fuzzy, substring, city-only, or provider-ID matching.
# Scoped to 2021–2024; historical name changes have explicit year intervals.
TEAMS = {
    108: ("Los Angeles Angels", "LA Angels", "L.A. Angels"),
    109: ("Arizona Diamondbacks", "Arizona D-backs", "Arizona Dbacks"),
    110: ("Baltimore Orioles",), 111: ("Boston Red Sox",), 112: ("Chicago Cubs",),
    113: ("Cincinnati Reds",), 115: ("Colorado Rockies",), 116: ("Detroit Tigers",),
    117: ("Houston Astros",), 118: ("Kansas City Royals",),
    119: ("Los Angeles Dodgers", "LA Dodgers", "L.A. Dodgers"),
    120: ("Washington Nationals",), 121: ("New York Mets", "NY Mets"),
    133: ("Oakland Athletics", "Oakland A's", "Oakland As"),
    134: ("Pittsburgh Pirates",), 135: ("San Diego Padres",), 136: ("Seattle Mariners",),
    137: ("San Francisco Giants", "SF Giants"),
    138: ("St. Louis Cardinals", "St Louis Cardinals", "Saint Louis Cardinals"),
    139: ("Tampa Bay Rays",), 140: ("Texas Rangers",), 141: ("Toronto Blue Jays",),
    142: ("Minnesota Twins",), 143: ("Philadelphia Phillies",), 144: ("Atlanta Braves",),
    145: ("Chicago White Sox",), 146: ("Miami Marlins",),
    147: ("New York Yankees", "NY Yankees"), 158: ("Milwaukee Brewers",),
}
TEAM_IDS = set(TEAMS) | {114}


def alias_key(name):
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def aliases_for(year):
    if not FIRST_YEAR <= year <= LAST_YEAR:
        return {}
    aliases = {key: names for key, names in TEAMS.items()}
    aliases[114] = ("Cleveland Indians",) if year == 2021 else ("Cleveland Guardians",)
    result = {}
    for team, names in aliases.items():
        for name in names:
            key = alias_key(name)
            if key in result and result[key] != team:
                raise ValueError("Ambiguous configured team alias")
            result[key] = team
    return result


def sha(data):
    return hashlib.sha256(data).hexdigest()


def is_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def json_bytes(data):
    return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode("utf-8")


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=odds.unique_object,
                      parse_constant=odds.invalid_constant)


@dataclass(frozen=True)
class Game:
    game_pk: int
    season: int
    game_type: str
    official_date: date
    scheduled_start_utc: datetime
    home_team_id: int
    away_team_id: int
    payload_sha256: str

    def row(self):
        return dict(zip(GAME_COLUMNS, (self.game_pk, self.season, self.game_type,
                                      self.official_date, self.scheduled_start_utc.isoformat(),
                                      self.home_team_id, self.away_team_id, self.payload_sha256)))


def read_games(payload, season):
    if not FIRST_YEAR <= season <= LAST_YEAR:
        raise ValueError("Only development seasons 2021–2024 are supported")
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8"), newline=""))
    if reader.fieldnames != list(GAME_COLUMNS):
        raise ValueError("Unexpected catalog columns (identities only; no outcomes)")
    games = {}
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError("Malformed catalog row")
        g = Game(int(row["game_pk"]), int(row["season"]), row["game_type"],
                 odds.day(row["official_date"]), odds.timestamp(row["scheduled_start_utc"]),
                 int(row["home_team_id"]), int(row["away_team_id"]), row["payload_sha256"])
        if (g.game_pk <= 0 or g.game_pk in games or g.season != season or g.game_type != "R"
                or g.official_date.year != season or g.scheduled_start_utc.year != season
                or g.home_team_id not in TEAM_IDS or g.away_team_id not in TEAM_IDS
                or g.home_team_id == g.away_team_id or not is_sha(g.payload_sha256)):
            raise ValueError("Invalid, duplicate, or out-of-scope canonical game identity")
        games[g.game_pk] = g
    if not games:
        raise ValueError("Empty catalog")
    return games


def write_catalog(directory, season, games, audit=None, *, synthetic_only=False):
    contents = odds.csv_bytes(GAME_COLUMNS, (g.row() for g in sorted(games, key=lambda g: g.game_pk)))
    validated = read_games(contents, season)
    if not synthetic_only:
        validate_audit(audit, season, len(validated))
    manifest = {"spec": CATALOG_SPEC, "season": season, "game_count": len(validated),
                "synthetic_only": synthetic_only, "games_sha256": sha(contents), "audit": audit}
    directory.mkdir(parents=True, exist_ok=False)
    SnapshotStore._write(directory / "games.csv", contents)
    SnapshotStore._write(directory / "manifest.json", json_bytes(manifest))
    return manifest


def validate_audit(audit, season, count):
    expected_scope = (f"season-{season}", f"{season}-01-01", f"{season}-12-31", "R")
    if (not isinstance(audit, dict) or tuple(audit.get(k) for k in
            ("job_name", "start_date", "end_date", "game_type")) != expected_scope
            or audit.get("status") != "queue_reconciled"
            or audit.get("archive_verification") != "size_and_sha256"
            or not count or any(audit.get("counts", {}).get(k) != count for k in
                                ("eligible", "canonical_games", "current_boxscores", "archive_files_verified"))
            or any(audit.get("affected_games", {}).get(k) != 0 for k in ("error", "incomplete"))):
        raise ValueError("Catalog requires a full-year reconciled development job and current archive hashes")


def export_catalog(season, root, directory):
    """Read-only export; call after ingestion, corrections and materialization stop."""
    if not FIRST_YEAR <= season <= LAST_YEAR:
        raise ValueError("Refusing non-development season")
    if directory.exists():
        raise ValueError("Output directory already exists")
    job = f"season-{season}"
    # Check scope before auditing: never audit a reserved-year job with a misleading name.
    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        scope = cursor.execute("SELECT start_date,end_date,game_type FROM raw.BackfillJob WHERE job_name=?", job).fetchone()
        if scope is None or tuple(scope) != (date(season, 1, 1), date(season, 12, 31), "R"):
            raise ValueError("Expected a full-year regular-season development backfill")
        bad = cursor.execute("""
            SELECT COUNT_BIG(*) FROM raw.BackfillGame q LEFT JOIN baseball.Game g ON q.game_pk=g.game_pk
            WHERE q.job_name=? AND q.is_eligible=1
              AND (g.game_pk IS NULL OR g.season<>? OR g.game_type<>'R')
        """, job, season).fetchone()[0]
        if bad:
            raise ValueError("Eligible queue contains missing or out-of-scope canonical identities")
        conn.commit()
    audit = quality.audit(job, root, verify_hashes=True)
    validate_audit(audit, season, audit["counts"]["eligible"])
    with closing(db.connect()) as conn:
        cursor = conn.cursor()
        cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;")
        rows = cursor.execute("""
            SELECT g.game_pk,g.season,g.game_type,g.official_date,g.scheduled_start_utc,
                   g.home_team_id,g.away_team_id,g.payload_sha256
            FROM raw.BackfillGame q JOIN baseball.Game g ON q.game_pk=g.game_pk
            WHERE q.job_name=? AND q.is_eligible=1 AND g.season=? AND g.game_type='R'
            ORDER BY g.game_pk
        """, job, season).fetchall()
        conn.commit()
    games = [Game(*row[:4], row[4].replace(tzinfo=timezone.utc), *row[5:7], row[7].strip()) for row in rows]
    return write_catalog(directory, season, games, audit)


def load_catalog(directory, *, synthetic_only):
    manifest_bytes = (directory / "manifest.json").read_bytes()
    meta = json.loads(manifest_bytes, object_pairs_hook=odds.unique_object, parse_constant=odds.invalid_constant)
    if (meta.get("spec") != CATALOG_SPEC or meta.get("synthetic_only") is not synthetic_only
            or type(meta.get("season")) is not int or not FIRST_YEAR <= meta["season"] <= LAST_YEAR):
        raise ValueError("Unexpected catalog scope or synthetic flag")
    payload = (directory / "games.csv").read_bytes()
    if sha(payload) != meta.get("games_sha256"):
        raise ValueError("Catalog hash mismatch")
    games = read_games(payload, meta["season"])
    if len(games) != meta.get("game_count"):
        raise ValueError("Catalog count mismatch")
    if not synthetic_only:
        validate_audit(meta.get("audit"), meta["season"], len(games))
    return games, {"season": meta["season"], "game_count": len(games),
                   "games_sha256": sha(payload), "manifest_sha256": sha(manifest_bytes)}


def load_import(directory):
    """Reparse exact archived provider bytes and verify all normalized artifacts."""
    meta = read_json(directory / "manifest.json")
    provider, digest = meta.get("provider"), meta.get("source_sha256")
    if (meta.get("spec") != odds.SPEC or provider not in odds.PROVIDERS or not is_sha(digest)
            or directory.name != odds.SPEC or directory.parent.name != digest
            or directory.parent.parent.name != provider or meta.get("last_development_year") != LAST_YEAR):
        raise ValueError("Invalid normalized import identity or directory")
    with (directory.parent / "source.json").open("rb") as stream:
        source = stream.read(odds.MAX_BYTES + 1)
    if len(source) > odds.MAX_BYTES or len(source) != meta.get("size_bytes") or sha(source) != digest:
        raise ValueError("Archived source hash or size mismatch")
    batch = odds.normalize(provider, source)
    for name, columns, rows in (("events.csv", odds.EVENT_COLUMNS, batch.events),
                                ("quotes.csv", odds.QUOTE_COLUMNS, batch.quotes),
                                ("rejections.csv", odds.REJECT_COLUMNS, batch.rejects)):
        expected = odds.csv_bytes(columns, rows)
        actual = (directory / name).read_bytes()
        if actual != expected or sha(actual) != meta.get("artifacts_sha256", {}).get(name):
            raise ValueError("Normalized import artifact mismatch")
    if (len(batch.events), len(batch.quotes), len(batch.rejects)) != tuple(meta.get(k) for k in
            ("events", "paired_quotes", "rejection_count")):
        raise ValueError("Normalized import count mismatch")
    return provider, digest, batch


def date_matches(event, game):
    d = event["provider_game_date"]
    return (abs((game.scheduled_start_utc.date() - game.official_date).days) <= 1 and
            abs((d - game.official_date).days) <= 1 and
            (d == game.official_date or (d == game.scheduled_start_utc.date()
                                         and d == event["provider_start_utc"].date())))


def start_delta(event, game):
    return abs((event["provider_start_utc"] - game.scheduled_start_utc).total_seconds())


def match_event(event, catalog, by_pair):
    year = event["provider_game_date"].year
    aliases = aliases_for(year)
    home, away = (aliases.get(alias_key(event[k])) for k in ("home_team", "away_team"))
    candidates = []
    chosen = None
    if not FIRST_YEAR <= year <= LAST_YEAR:
        status = "unsupported_season"
    elif year not in catalog:
        status = "catalog_season_missing"
    elif home is None or away is None:
        status = "unknown_team_alias"
    elif home == away:
        status = "same_team_alias"
    else:
        oriented = [g for g in by_pair[(year, home, away)] if date_matches(event, g)]
        candidates = [g for g in oriented if start_delta(event, g) <= START_TOLERANCE_SECONDS]
        reversed_candidates = [g for g in by_pair[(year, away, home)]
                               if date_matches(event, g) and start_delta(event, g) <= START_TOLERANCE_SECONDS]
        if reversed_candidates:
            candidates += reversed_candidates
            status = "ambiguous_candidates" if len(candidates) > 1 else "orientation_mismatch"
        elif len(candidates) > 1:
            status = "ambiguous_candidates"
        elif len(candidates) == 1:
            # Multiple same-date games (often doubleheaders) require an exact unique
            # scheduled start; a near time alone is not sufficient to distinguish them.
            same_day = [g for g in by_pair[(year, home, away)]
                        if g.official_date == candidates[0].official_date]
            if len(same_day) > 1 and start_delta(event, candidates[0]) != 0:
                status, candidates = "doubleheader_requires_exact_start", same_day
            else:
                status, chosen = "matched", candidates[0]
        else:
            status = "start_outside_tolerance" if oriented else "no_oriented_game_on_date"
    return home, away, status, candidates, chosen


def match(import_dirs, catalog_dirs, directory, *, synthetic_only=False):
    if directory.exists():
        raise ValueError("Output directory already exists")
    catalog, games, lineage = {}, {}, []
    by_pair = defaultdict(list)
    for item in catalog_dirs:
        loaded, meta = load_catalog(item, synthetic_only=synthetic_only)
        if meta["season"] in catalog or set(games) & set(loaded):
            raise ValueError("Duplicate catalog season or canonical game ID")
        catalog[meta["season"]] = loaded
        games.update(loaded)
        lineage.append(meta)
        for g in loaded.values():
            by_pair[(g.season, g.home_team_id, g.away_team_id)].append(g)
    if not catalog:
        raise ValueError("At least one catalog is required")
    imports, output = {}, []
    for item in import_dirs:
        provider, digest, batch = load_import(item)
        key = (provider, digest)
        if key in imports:
            raise ValueError("Duplicate source import supplied")
        imports[key] = {"provider": provider, "source_sha256": digest, "events": len(batch.events),
                        "paired_quotes": len(batch.quotes),
                        "import_manifest_sha256": sha((item / "manifest.json").read_bytes())}
        counts = Counter(q["event_ordinal"] for q in batch.quotes)
        for event in batch.events:
            home, away, status, candidates, chosen = match_event(event, catalog, by_pair)
            row = {**event, "provider": provider, "source_sha256": digest, "home_team_id": home,
                   "away_team_id": away, "quote_count": counts[event["event_ordinal"]],
                   "initial_status": status, "status": status,
                   "candidate_game_pks": ";".join(str(g.game_pk) for g in sorted(candidates, key=lambda g:g.game_pk)),
                   "provisional_game_pk": chosen.game_pk if chosen else None,
                   "game_pk": None, "game_payload_sha256": None, "start_delta_seconds": None,
                   "matched_source_event_count": None}
            output.append(row)
    if not imports or not output:
        raise ValueError("At least one accepted source event is required")
    # Provider ID reuse across observations must agree on a unique canonical identity.
    by_id, by_game = defaultdict(list), defaultdict(list)
    for r in output:
        if r["provider_event_id"] is not None:
            by_id[(r["provider"], r["provider_event_id"])].append(r)
        if r["initial_status"] == "matched":
            by_game[(r["provider"], r["provisional_game_pk"])].append(r)
    for rows in by_id.values():
        resolved = {r["provisional_game_pk"] for r in rows}
        identities = {(r["provider_game_date"], r["home_team_id"], r["away_team_id"]) for r in rows}
        if len(rows) > 1 and (len(resolved) != 1 or (None in resolved and len(identities) != 1)):
            for r in rows:
                r["status"] = "provider_event_id_conflict"
    for rows in by_game.values():
        ids = {r["provider_event_id"] for r in rows if r["provider_event_id"] is not None}
        source_counts = Counter(r["source_sha256"] for r in rows)
        if len(ids) > 1 or max(source_counts.values()) > 1:
            for r in rows:
                if r["status"] == "matched":
                    r["status"] = "multiple_source_events_for_game"
    # Distinct files may repeat the same provider/game evidence, never collapse or select their quotes.
    overlap = Counter((r["provider"], r["provisional_game_pk"]) for r in output if r["status"] == "matched")
    for r in output:
        if r["status"] == "matched":
            g = games[r["provisional_game_pk"]]
            r.update(game_pk=g.game_pk, game_payload_sha256=g.payload_sha256,
                     start_delta_seconds=start_delta(r, g),
                     matched_source_event_count=overlap[(r["provider"], g.game_pk)])
    output.sort(key=lambda r: (r["provider"], r["source_sha256"], r["event_ordinal"]))
    contents = odds.csv_bytes(MATCH_COLUMNS, output)
    matched = [r for r in output if r["status"] == "matched"]
    report = {"spec": SPEC, "synthetic_only": synthetic_only, "start_tolerance_seconds": START_TOLERANCE_SECONDS,
              "first_development_year": FIRST_YEAR, "last_development_year": LAST_YEAR,
              "sources": [imports[k] for k in sorted(imports)], "catalogs": sorted(lineage, key=lambda m:m["season"]),
              "events": len(output), "matched_events": len(matched), "unmatched_events": len(output)-len(matched),
              "distinct_games": len({r["game_pk"] for r in matched}), "statuses": dict(Counter(r["status"] for r in output)),
              "matched_event_quote_count": sum(r["quote_count"] for r in matched),
              "overlapping_provider_game_groups": sum(n > 1 for n in overlap.values()),
              "eligible_for_point_in_time_evaluation": False, "quotes_reconciled": False,
              "matches_sha256": sha(contents)}
    directory.mkdir(parents=True, exist_ok=False)
    SnapshotStore._write(directory / "matches.csv", contents)
    SnapshotStore._write(directory / "manifest.json", json_bytes(report))
    return report


def smoke(directory):
    """Entirely fictional schedule and quotes; exercises exact same archive and matcher paths."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        starts = odds.timestamp("2024-07-01T20:05:00Z")
        games = [Game(999000101, 2024, "R", starts.date(), starts, 137, 119, "a"*64)]
        catalog = root / "catalog"
        write_catalog(catalog, 2024, games, synthetic_only=True)
        fixture = {"game": {"game_id": "synthetic-identity-smoke", "season": 2024, "season_type": "regular",
                            "date": "2024-07-01", "starts_at": starts.isoformat(),
                            "home": {"name": "San Francisco Giants"}, "away": {"name": "LA Dodgers"}},
                   "movement": {"samplebook": [{"captured_at": "2024-07-01T19:00:00Z", "home_ml": -120, "away_ml": 110}]}}
        path = root / "source.json"
        path.write_bytes(json_bytes(fixture))
        report, _ = odds.archive("fastballapi", path, root / "archive")
        imported = (root / "archive" / report["relative_path"]).parent / odds.SPEC
        return match([imported], [catalog], directory, synthetic_only=True)
