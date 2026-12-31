"""Offline, provenance-first historical moneyline staging (no network calls)."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from .raw import SnapshotStore, utc_now

PROVIDERS = ("fastballapi", "sbr_bulk")
SPEC = "free_moneyline_v1"
LAST_DEVELOPMENT_YEAR = 2024
MAX_BYTES = 256 * 1024 * 1024
EVENT_COLUMNS = ("event_ordinal", "source_locator", "provider_event_id", "provider_game_date",
                 "provider_start_utc", "home_team", "away_team")
QUOTE_COLUMNS = ("quote_ordinal", "event_ordinal", "bookmaker", "quote_kind", "captured_utc",
                 "home_price_american", "away_price_american")
REJECT_COLUMNS = ("source_locator", "reason")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def invalid_constant(_):
    raise ValueError("Nonstandard JSON numeric constant")


def timestamp(value):
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("Missing ISO timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp must include an explicit UTC offset")
    return parsed.astimezone(timezone.utc)


def day(value):
    if not isinstance(value, str):
        raise ValueError("Missing source date")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Source date must be YYYY-MM-DD")
    return parsed


def text(value, length):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing text field")
    value = value.strip()
    if len(value.encode("utf-16-le")) // 2 > length or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid text field")
    return value


def american(value):
    # Do not coerce strings, floats, booleans, or unknown placeholders.
    return type(value) is int and 100 <= abs(value) <= 2147483647


def obj(value):
    if not isinstance(value, dict):
        raise ValueError("Expected object")
    return value


@dataclass
class Batch:
    provider: str
    events: list[dict] = field(default_factory=list)
    quotes: list[dict] = field(default_factory=list)
    rejects: list[dict] = field(default_factory=list)
    excluded: Counter = field(default_factory=Counter)

    def reject(self, locator, reason):
        self.rejects.append({"source_locator": locator, "reason": reason})

    def event(self, locator, event_id, game_date, start, home, away):
        # Outcomes from these retrospective sources are deliberately not read.
        if game_date.year > LAST_DEVELOPMENT_YEAR or start.year > LAST_DEVELOPMENT_YEAR:
            self.excluded["reserved_season"] += 1
            return None
        # Source calendar dates may be local while start times are UTC.
        if abs((start.date() - game_date).days) > 1:
            raise ValueError("Source date and start time disagree")
        home, away = text(home, 128), text(away, 128)
        if home.casefold() == away.casefold():
            raise ValueError("Same home and away team")
        ordinal = len(self.events) + 1
        self.events.append(dict(zip(EVENT_COLUMNS, (ordinal, locator, event_id, game_date,
                                                    start, home, away))))
        return ordinal

    def quote(self, event, book, kind, captured, home, away, locator):
        if not american(home) or not american(away):
            self.reject(locator, "missing_or_invalid_two_sided_american_prices")
            return
        self.quotes.append(dict(zip(QUOTE_COLUMNS, (len(self.quotes) + 1, event, book, kind,
                                                   captured, home, away))))


def fastball(data, batch):
    # REST documents a data envelope; tolerate the unwrapped documented response
    # when a user exports it from an API client. Do not flatten arbitrary arrays.
    data = obj(data)
    if "data" in data:
        data = obj(data["data"])
    game = obj(data.get("game"))
    try:
        game_date = day(game.get("date"))
        if game_date.year > LAST_DEVELOPMENT_YEAR:
            batch.excluded["reserved_season"] += 1
            return
        if game.get("season_type") != "regular":
            batch.excluded["not_regular_season"] += 1
            return
        if type(game.get("season")) is not int or game["season"] != game_date.year:
            raise ValueError("Season does not match source date")
        start = timestamp(game.get("starts_at"))
        event_id = text(game.get("game_id"), 128)
        event = batch.event("game", event_id, game_date, start,
                            obj(game.get("home")).get("name"), obj(game.get("away")).get("name"))
    except (ValueError, TypeError, UnicodeError):
        batch.reject("game", "invalid_event_identity")
        return
    if event is None:
        return
    movement = obj(data.get("movement"))
    if not movement:
        batch.reject("game", "no_bookmakers")
    book_counts = Counter(k.strip().casefold() for k in movement)
    for index, (raw_book, snapshots) in enumerate(movement.items(), 1):
        loc = f"game/movement/{index}"
        try:
            book = text(text(raw_book, 128).casefold(), 128)
        except (ValueError, UnicodeError):
            batch.reject(loc, "invalid_bookmaker")
            continue
        if book_counts[book] != 1:
            batch.reject(loc, "duplicate_bookmaker")
            continue
        if not isinstance(snapshots, list) or not snapshots:
            batch.reject(loc, "missing_snapshots")
            continue
        # Reject all rows at a duplicated capture time (even identical quotes).
        # Never choose a revision based on price or position in the feed.
        parsed = []
        for n, quote in enumerate(snapshots, 1):
            rowloc = f"{loc}/{n}"
            try:
                quote = obj(quote)
                captured = timestamp(quote.get("captured_at"))
            except (ValueError, TypeError):
                batch.reject(rowloc, "invalid_capture_timestamp")
                continue
            parsed.append((captured, quote, rowloc))
        counts = Counter(captured for captured, _, _ in parsed)
        for captured, quote, rowloc in parsed:
            if counts[captured] != 1:
                batch.reject(rowloc, "duplicate_capture_timestamp")
            elif captured >= start:
                batch.reject(rowloc, "capture_not_before_provider_start")
            else:
                batch.quote(event, book, "snapshot", captured, quote.get("home_ml"),
                            quote.get("away_ml"), rowloc)


def sbr(data, batch):
    data = obj(data)
    for source_day, games in sorted(data.items()):
        game_date = day(source_day)
        if not isinstance(games, list):
            raise ValueError("Expected date-keyed game arrays")
        if game_date.year > LAST_DEVELOPMENT_YEAR:
            batch.excluded["reserved_season"] += len(games)
            continue
        for index, item in enumerate(games, 1):
            locator = f"{source_day}/{index}"
            try:
                item = obj(item)
                game = obj(item.get("gameView"))
                if game.get("gameType") != "R":
                    batch.excluded["not_regular_season"] += 1
                    continue
                start = timestamp(game.get("startDate"))
                event = batch.event(locator, None, game_date, start,
                                    obj(game.get("homeTeam")).get("fullName"),
                                    obj(game.get("awayTeam")).get("fullName"))
            except (ValueError, TypeError, UnicodeError):
                batch.reject(locator, "invalid_event_identity")
                continue
            if event is None:
                continue
            market = item.get("odds")
            books = market.get("moneyline") if isinstance(market, dict) else None
            if not isinstance(books, list) or not books:
                batch.reject(locator, "no_moneyline_books")
                continue
            counts = Counter(b["sportsbook"].strip().casefold() for b in books
                             if isinstance(b, dict) and isinstance(b.get("sportsbook"), str))
            for n, book in enumerate(books, 1):
                loc = f"{locator}/moneyline/{n}"
                try:
                    book = obj(book)
                    key = text(text(book.get("sportsbook"), 128).casefold(), 128)
                except (ValueError, UnicodeError):
                    batch.reject(loc, "invalid_bookmaker")
                    continue
                if counts[key] != 1:
                    batch.reject(loc, "duplicate_bookmaker")
                    continue
                for field_name, kind in (("openingLine", "opening_untimed"),
                                         ("currentLine", "current_untimed")):
                    line = book.get(field_name)
                    if not isinstance(line, dict):
                        batch.reject(f"{loc}/{field_name}", "missing_line")
                        continue
                    batch.quote(event, key, kind, None, line.get("homeOdds"),
                                line.get("awayOdds"), f"{loc}/{field_name}")


def normalize(provider, payload):
    if provider not in PROVIDERS:
        raise ValueError("Unknown free odds provider")
    data = json.loads(payload, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    batch = Batch(provider)
    (fastball if provider == "fastballapi" else sbr)(data, batch)
    return batch


def csv_bytes(columns, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return stream.getvalue().encode("utf-8")


def archive(provider, path: Path, root: Path):
    if provider not in PROVIDERS:
        raise ValueError("Unknown free odds provider")
    with path.open("rb") as stream:
        payload = stream.read(MAX_BYTES + 1)
    if not payload or len(payload) > MAX_BYTES:
        raise ValueError("Source file must be nonempty and no larger than 256 MiB")
    digest = hashlib.sha256(payload).hexdigest()
    relative = Path(provider) / digest / "source.json"
    directory = root / relative.parent
    # The exact original bytes survive parsing failures and DB errors.
    SnapshotStore._write(root / relative, payload)
    batch = normalize(provider, payload)
    artifacts = {}
    for name, columns, rows in (("events.csv", EVENT_COLUMNS, batch.events),
                                ("quotes.csv", QUOTE_COLUMNS, batch.quotes),
                                ("rejections.csv", REJECT_COLUMNS, batch.rejects)):
        contents = csv_bytes(columns, rows)
        SnapshotStore._write(directory / SPEC / name, contents)
        artifacts[name] = hashlib.sha256(contents).hexdigest()
    report = {
        "spec": SPEC, "provider": provider, "source_sha256": digest,
        "relative_path": relative.as_posix(), "size_bytes": len(payload),
        "events": len(batch.events), "paired_quotes": len(batch.quotes),
        "events_with_quotes": len({q["event_ordinal"] for q in batch.quotes}),
        "quote_kinds": dict(Counter(q["quote_kind"] for q in batch.quotes)),
        "bookmakers": dict(Counter(q["bookmaker"] for q in batch.quotes)),
        "events_by_year": dict(Counter(str(e["provider_game_date"].year) for e in batch.events)),
        "rejection_count": len(batch.rejects),
        "reasons": dict(Counter(r["reason"] for r in batch.rejects)),
        "excluded": dict(batch.excluded),
        "last_development_year": LAST_DEVELOPMENT_YEAR,
        "matched_to_mlb_games": False, "eligible_for_point_in_time_evaluation": False,
        "artifacts_sha256": artifacts,
    }
    SnapshotStore._write(directory / SPEC / "manifest.json",
                         (json.dumps(report, sort_keys=True, indent=2) + "\n").encode("utf-8"))
    return report, batch


def run(provider, path, root, *, load_sql=False):
    report, batch = archive(provider, path, root)
    if load_sql and batch.quotes:
        from . import market_store
        report["sql_disposition"] = market_store.load(report, batch, imported_at=utc_now())
    else:
        report["sql_disposition"] = "not_loaded"
    return report
