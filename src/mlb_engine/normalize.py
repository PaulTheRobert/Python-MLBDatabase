"""Normalize final games without manufacturing values for missing measurements."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any


class FeedError(ValueError):
    pass


def object_at(parent: dict, key: str) -> dict:
    value = parent.get(key)
    return value if isinstance(value, dict) else {}


def require_int(value: Any, field: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise FeedError(f"Missing or invalid {field}: {value!r}")
    return value


def optional_number(value: Any) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise FeedError(f"Invalid numeric measurement: {value!r}")
    return float(value)


def optional_int(value: Any, field: str) -> int | None:
    return None if value is None else require_int(value, field)


def optional_bool(value: Any) -> bool | None:
    if value is None or type(value) is bool:
        return value
    raise FeedError(f"Invalid boolean: {value!r}")


def optional_text(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise FeedError(f"Invalid text value: {value!r}")


def timestamp(value: Any, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("timezone missing")
        # SQL DATETIME2 has no zone; this module's contract is UTC.
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (AttributeError, TypeError, ValueError) as exc:
        raise FeedError(f"Invalid UTC timestamp {field}: {value!r}") from exc


def optional_timestamp(value: Any, field: str) -> datetime | None:
    return None if value is None else timestamp(value, field)


def is_final(status: dict) -> bool:
    # MLB represents several terminal states. A suspended/cancelled/postponed
    # game is never accepted merely because the abstract state is "Final".
    detailed = str(status.get("detailedState", "")).casefold()
    return (status.get("abstractGameState") == "Final"
            and (detailed == "final" or detailed.startswith("final:")
                 or detailed in {"game over", "completed early"}
                 or detailed.startswith("completed early:")))


@dataclass(frozen=True)
class NormalizedGame:
    game: dict
    plays: list[dict]
    pitches: list[dict]


def normalize(payload: bytes, *, expected_game_pk: int) -> NormalizedGame:
    try:
        feed = json.loads(payload)
    except (ValueError, UnicodeError) as exc:
        raise FeedError("Invalid JSON game feed") from exc
    if not isinstance(feed, dict):
        raise FeedError("Expected game feed object")

    gd = object_at(feed, "gameData")
    live = object_at(feed, "liveData")
    meta = object_at(gd, "game")
    game_pk = require_int(feed.get("gamePk", meta.get("pk")), "gamePk", 1)
    if game_pk != expected_game_pk or meta.get("pk", game_pk) != game_pk:
        raise FeedError("Requested gamePk does not match feed")
    status = object_at(gd, "status")
    if not is_final(status):
        raise FeedError(f"Game {game_pk} is not a supported final game: {status.get('detailedState')!r}")

    season_raw = meta.get("season")
    if not isinstance(season_raw, (str, int)) or not str(season_raw).isdigit():
        raise FeedError("Missing or invalid season")
    season = int(season_raw)
    gtype = meta.get("type")
    if not isinstance(gtype, str) or not 1 <= len(gtype) <= 2:
        raise FeedError("Missing/invalid source game type")
    dates = object_at(gd, "datetime")
    try:
        official_date = date.fromisoformat(dates["officialDate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError("Missing or invalid officialDate") from exc
    teams = object_at(gd, "teams")
    home = require_int(object_at(teams, "home").get("id"), "home team", 1)
    away = require_int(object_at(teams, "away").get("id"), "away team", 1)
    if home == away:
        raise FeedError("Home and away teams identical")
    linescore = object_at(object_at(live, "linescore"), "teams")
    home_runs = require_int(object_at(linescore, "home").get("runs"), "home runs")
    away_runs = require_int(object_at(linescore, "away").get("runs"), "away runs")

    # Independently compare the boxscore batting runs when provided in the feed.
    box_teams = object_at(object_at(live, "boxscore"), "teams")
    box_scores = {}
    for side, expected in (("home", home_runs), ("away", away_runs)):
        box_runs = object_at(object_at(object_at(box_teams, side), "teamStats"), "batting").get("runs")
        if box_runs is not None and require_int(box_runs, f"{side} boxscore runs") != expected:
            raise FeedError(f"{side} boxscore runs disagree with linescore")
        box_scores[side] = box_runs

    game = {
        "game_pk": game_pk, "season": season, "game_type": gtype,
        "official_date": official_date, "scheduled_start_utc": timestamp(dates.get("dateTime"), "dateTime"),
        "status": str(status["detailedState"]), "home_team_id": home, "away_team_id": away,
        "venue_id": optional_int(object_at(gd, "venue").get("id"), "venue id"),
        "home_runs": home_runs, "away_runs": away_runs,
    }

    all_plays = object_at(live, "plays").get("allPlays")
    if not isinstance(all_plays, list) or not all_plays:
        raise FeedError("Final game has no plays")
    plays, pitches = [], []
    seen_plays, seen_pitches = set(), set()
    for play_position, play in enumerate(all_plays):
        if not isinstance(play, dict):
            raise FeedError("Unexpected non-object play")
        index = require_int(play.get("atBatIndex"), "atBatIndex")
        if index in seen_plays:
            raise FeedError(f"Duplicate atBatIndex {index}")
        seen_plays.add(index)
        about, matchup, result = (object_at(play, k) for k in ("about", "matchup", "result"))
        if about.get("isComplete") is False:
            # MLB can leave a terminal weather/status advisory open even
            # though the game has officially completed early. It is a source
            # play row, not a completed competitive play or plate appearance.
            detail = game["status"].casefold()
            early = detail == "completed early" or detail.startswith("completed early:")
            terminal = play_position == len(all_plays) - 1 and index == max(seen_plays)
            same_score = (type(result.get("homeScore")) is int
                          and type(result.get("awayScore")) is int
                          and (result["homeScore"], result["awayScore"]) == (home_runs, away_runs))
            previous_matches = (bool(plays) and plays[-1]["is_complete"] is True
                                and (plays[-1]["home_score"], plays[-1]["away_score"])
                                == (home_runs, away_runs))
            box_matches = box_scores == {"home": home_runs, "away": away_runs}
            if not (early and terminal and same_score and previous_matches and box_matches
                    and result.get("eventType") == "game_advisory"
                    and result.get("isOut") is False
                    and about.get("isScoringPlay") is False
                    and about.get("hasOut") is False
                    and type(result.get("rbi")) is int and result["rbi"] == 0):
                raise FeedError(f"Incomplete play {index} in final game")
            # Preserve is_complete=False and the original event type. Do not
            # infer a PA, an out, or an official completion timestamp.
        pitcher = optional_int(object_at(matchup, "pitcher").get("id"), "pitcher id")
        batter = optional_int(object_at(matchup, "batter").get("id"), "batter id")
        plays.append({
            "game_pk": game_pk, "at_bat_index": index,
            "inning": require_int(about.get("inning"), "inning", 1),
            "half_inning": optional_text(about.get("halfInning")),
            "pitcher_id": pitcher, "batter_id": batter,
            "pitch_hand": optional_text(object_at(matchup, "pitchHand").get("code")),
            "bat_side": optional_text(object_at(matchup, "batSide").get("code")),
            "start_utc": optional_timestamp(about.get("startTime"), "play start"),
            "end_utc": optional_timestamp(about.get("endTime"), "play end"),
            "is_complete": optional_bool(about.get("isComplete")),
            "is_scoring_play": optional_bool(about.get("isScoringPlay")),
            "result_type": optional_text(result.get("type")),
            "event_type": optional_text(result.get("eventType")),
            "event_name": optional_text(result.get("event")),
            "rbi": optional_int(result.get("rbi"), "rbi"),
            "home_score": optional_int(result.get("homeScore"), "home score"),
            "away_score": optional_int(result.get("awayScore"), "away score"),
        })
        events = play.get("playEvents")
        if not isinstance(events, list):
            raise FeedError(f"No event list for play {index}")
        for position, event in enumerate(events):
            if not isinstance(event, dict):
                raise FeedError(f"Unexpected non-object event in play {index}")
            if event.get("isPitch") is not True:
                continue
            event_index = require_int(event.get("index", position), "pitch event index")
            key = (index, event_index)
            if key in seen_pitches:
                raise FeedError(f"Duplicate pitch key {key}")
            seen_pitches.add(key)
            details, count, pd, hd = (object_at(event, k) for k in ("details", "count", "pitchData", "hitData"))
            coords, breaks = object_at(pd, "coordinates"), object_at(pd, "breaks")
            row = {
                "game_pk": game_pk, "at_bat_index": index, "event_index": event_index,
                "source_play_id": optional_text(event.get("playId")),
                "pitch_number": optional_int(event.get("pitchNumber"), "pitch number"),
                "start_utc": optional_timestamp(event.get("startTime"), "pitch start"),
                "end_utc": optional_timestamp(event.get("endTime"), "pitch end"),
                "pitch_type": optional_text(object_at(details, "type").get("code")),
                "call_code": optional_text(object_at(details, "call").get("code")),
                "is_ball": optional_bool(details.get("isBall")),
                "is_strike": optional_bool(details.get("isStrike")),
                "is_in_play": optional_bool(details.get("isInPlay")),
                "balls_after": optional_int(count.get("balls"), "balls"),
                "strikes_after": optional_int(count.get("strikes"), "strikes"),
                "outs_after": optional_int(count.get("outs"), "outs"),
                "zone": optional_int(pd.get("zone"), "zone"),
            }
            for dest, src, path in (
                ("start_speed", "startSpeed", pd), ("end_speed", "endSpeed", pd),
                ("strike_zone_top", "strikeZoneTop", pd), ("strike_zone_bottom", "strikeZoneBottom", pd),
                ("plate_x", "pX", coords), ("plate_z", "pZ", coords),
                ("pfx_x", "pfxX", coords), ("pfx_z", "pfxZ", coords),
                ("x0", "x0", coords), ("y0", "y0", coords), ("z0", "z0", coords),
                ("vx0", "vX0", coords), ("vy0", "vY0", coords), ("vz0", "vZ0", coords),
                ("ax", "aX", coords), ("ay", "aY", coords), ("az", "aZ", coords),
                ("spin_rate", "spinRate", breaks), ("spin_direction", "spinDirection", breaks),
                ("break_angle", "breakAngle", breaks), ("break_length", "breakLength", breaks),
                ("launch_speed", "launchSpeed", hd), ("launch_angle", "launchAngle", hd),
                ("hit_distance", "totalDistance", hd),
            ):
                row[dest] = optional_number(path.get(src))
            row["trajectory"] = optional_text(hd.get("trajectory"))
            pitches.append(row)
    last = plays[-1]
    if last["home_score"] is not None and last["away_score"] is not None:
        if (last["home_score"], last["away_score"]) != (home_runs, away_runs):
            raise FeedError("Last play score disagrees with final linescore")
    # Reject implausibly empty completed games instead of silently producing a false
    # success. Nonstandard games can be separately researched/quarantined.
    if not pitches:
        raise FeedError("Final game has no pitch events")
    return NormalizedGame(game, plays, pitches)
