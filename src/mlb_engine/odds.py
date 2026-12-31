"""One explicitly requested historical MLB market snapshot; no wagering."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from . import features

PROVIDER = "the_odds_api"
ENDPOINT = "https://api.the-odds-api.com/v4/historical/sports/baseball_mlb/odds/"
SPEC = "historical_h2h_snapshot_v1"
MAX_SNAPSHOT_AGE = timedelta(minutes=10)
MAX_BOOK_AGE = timedelta(minutes=30)
QUOTE_COLUMNS = ("provider", "event_id", "home_team", "away_team", "provider_commence_utc",
                 "snapshot_utc", "bookmaker_key", "bookmaker_update_utc", "market_update_utc",
                 "market", "home_price_american", "away_price_american")
REJECT_COLUMNS = ("event_id", "bookmaker_key", "reason")


def timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("Expected ISO UTC timestamp ending in Z")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def utc(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def american(value):
    return type(value) is int and abs(value) >= 100


def normalize(payload: bytes, requested: datetime) -> tuple[str, list[dict], list[dict], int]:
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise ValueError("Invalid historical snapshot envelope")
    snapshot = timestamp(data.get("timestamp"))
    if snapshot > requested or requested - snapshot > MAX_SNAPSHOT_AGE:
        raise ValueError("Historical snapshot is after request or too stale")
    quotes, rejects, seen = [], [], set()
    for event in data["data"]:
        if not isinstance(event, dict):
            raise ValueError("Invalid event object")
        eid, home, away = (event.get(k) for k in ("id", "home_team", "away_team"))
        if not all(isinstance(s,str) and s.strip() for s in (eid,home,away)) or home == away:
            raise ValueError("Invalid event identity or participants")
        if eid in seen:
            raise ValueError("Duplicate event ID in snapshot")
        seen.add(eid)

        def reject(reason, book=None):
            rejects.append({"event_id":eid, "bookmaker_key":book, "reason":reason})

        if event.get("sport_key") != "baseball_mlb":
            reject("unexpected_sport")
            continue
        commence = timestamp(event.get("commence_time"))
        if snapshot >= commence or requested >= commence:
            reject("not_pregame_at_requested_time")
            continue
        books = event.get("bookmakers")
        if not isinstance(books,list) or not books:
            reject("no_bookmakers")
            continue
        keys = [b.get("key") for b in books if isinstance(b,dict)]
        if len(keys) != len(books) or any(not isinstance(k,str) or not k for k in keys) or len(set(keys)) != len(keys):
            reject("invalid_or_duplicate_bookmaker")
            continue
        for book in books:
            key = book["key"]
            markets = book.get("markets")
            if not isinstance(markets,list):
                reject("missing_markets",key)
                continue
            h2h = [m for m in markets if isinstance(m,dict) and m.get("key") == "h2h"]
            if len(h2h) != 1:
                reject("missing_or_duplicate_h2h",key)
                continue
            market = h2h[0]
            try:
                book_update = timestamp(book.get("last_update"))
                market_update = timestamp(market["last_update"]) if "last_update" in market else None
            except (ValueError, TypeError):
                reject("missing_or_invalid_update_timestamp",key)
                continue
            times = [book_update] + ([market_update] if market_update else [])
            if any(t > snapshot for t in times):
                reject("update_after_snapshot",key)
                continue
            if any(snapshot - t > MAX_BOOK_AGE for t in times):
                reject("stale_book_or_market_update",key)
                continue
            outcomes = market.get("outcomes")
            if not isinstance(outcomes,list) or len(outcomes) != 2 or not all(isinstance(o,dict) for o in outcomes):
                reject("not_two_sided",key)
                continue
            if not all(isinstance(o.get("name"),str) and american(o.get("price")) for o in outcomes):
                reject("invalid_american_price_or_selection",key)
                continue
            prices = {o["name"]:o["price"] for o in outcomes}
            if set(prices) != {home,away}:
                reject("outcomes_do_not_match_teams",key)
                continue
            quotes.append({"provider":PROVIDER,"event_id":eid,"home_team":home,"away_team":away,
                           "provider_commence_utc":utc(commence),"snapshot_utc":utc(snapshot),
                           "bookmaker_key":key,"bookmaker_update_utc":utc(book_update),
                           "market_update_utc":utc(market_update) if market_update else None,
                           "market":"h2h","home_price_american":prices[home],"away_price_american":prices[away]})
    return utc(snapshot),quotes,rejects,len(data["data"])


def fetch(requested: datetime, output: Path) -> dict:
    # The caller explicitly authorizes one historical request (10 credits
    # for one region and one market under the documented quota). No auto retry.
    dest = output.resolve()
    if dest.exists():
        raise ValueError("Output directory already exists; no request made")
    key = os.getenv("MLB_ODDS_API_KEY")
    if not key or any(c.isspace() for c in key):
        raise ValueError("Set MLB_ODDS_API_KEY in your local shell")
    if requested >= datetime.now(requested.tzinfo):
        raise ValueError("Historical request must be in the past")
    params = {"regions":"us","markets":"h2h","oddsFormat":"american","dateFormat":"iso",
              "date":requested.isoformat(timespec="seconds").replace("+00:00","Z")}
    try:
        with urlopen(ENDPOINT+"?"+urlencode({**params,"apiKey":key}),timeout=30) as response:
            payload = response.read(16*1024*1024+1)
            usage = {h:response.headers.get(h) for h in ("x-requests-remaining","x-requests-used","x-requests-last")}
    except HTTPError as exc:
        raise RuntimeError(f"Historical odds HTTP {exc.code}; check quota, plan and request") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise RuntimeError("Historical odds network failure; inspect quota before retrying") from None
    if len(payload) > 16*1024*1024:
        raise ValueError("Historical snapshot exceeded response size limit")
    return archive(payload,requested,dest,usage=usage)


def archive(payload,requested,dest,*,usage=None):
    """Archive exact provider bytes (including validation failures); local only."""
    dest = dest.resolve()
    if dest.exists():
        raise ValueError("Output directory already exists")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mlb-odds-",dir=dest.parent) as tmp:
        stage=Path(tmp)/"snapshot"; stage.mkdir()
        (stage/"snapshot.json").write_bytes(payload)
        result={"spec":SPEC,"provider":PROVIDER,"requested_utc":utc(requested),
                "fetched_utc":utc(datetime.now(requested.tzinfo)),
                "region":"us","market":"h2h","odds_format":"american",
                "validation_status":"invalid","usage":usage or {},
                "artifacts":[{"filename":"snapshot.json","sha256":hashlib.sha256(payload).hexdigest()}]}
        try:
            snapshot,quotes,rejects,events=normalize(payload,requested)
            result.update(validation_status="validated",snapshot_utc=snapshot,
                          provider_event_count=events,paired_quotes=len(quotes),rejections=len(rejects),
                          matched_to_mlb_games=False)
            result["artifacts"].extend([features.write_csv(stage/"quotes.csv",QUOTE_COLUMNS,quotes),
                                        features.write_csv(stage/"rejections.csv",REJECT_COLUMNS,rejects)])
        except (ValueError, TypeError, KeyError):
            # Do not echo arbitrary provider content or URLs.
            result["validation_error"]="Invalid snapshot envelope, identity, or timestamp; inspect local raw response"
        (stage/"manifest.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
        if dest.exists():
            raise ValueError("Output directory already exists")
        os.rename(stage,dest)
    return {"output_dir":str(dest),**result}
