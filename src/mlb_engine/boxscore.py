"""Official final-feed boxscore extraction; do not infer stats from pitch events."""

from __future__ import annotations

import json
from dataclasses import dataclass

from .normalize import FeedError, is_final, object_at, optional_int, optional_text, require_int

BAT_FIELDS = {
    "plate_appearances": "plateAppearances", "at_bats": "atBats",
    "runs": "runs", "hits": "hits", "doubles": "doubles", "triples": "triples",
    "home_runs": "homeRuns", "rbi": "rbi", "walks": "baseOnBalls",
    "intentional_walks": "intentionalWalks", "strikeouts": "strikeOuts",
    "hit_by_pitch": "hitByPitch", "sac_flies": "sacFlies", "sac_bunts": "sacBunts",
    "stolen_bases": "stolenBases", "caught_stealing": "caughtStealing",
    "ground_into_double_play": "groundIntoDoublePlay", "left_on_base": "leftOnBase",
}
PITCH_FIELDS = {
    "games_started": "gamesStarted", "batters_faced": "battersFaced",
    "runs": "runs", "earned_runs": "earnedRuns", "hits": "hits", "home_runs": "homeRuns",
    "walks": "baseOnBalls", "intentional_walks": "intentionalWalks", "strikeouts": "strikeOuts",
    "hit_batsmen": "hitBatsmen", "number_of_pitches": "numberOfPitches",
    "pitches_thrown": "pitchesThrown", "balls": "balls", "strikes": "strikes",
    "wild_pitches": "wildPitches", "balks": "balks",
}


def stats(raw: dict, mapping: dict[str, str]) -> dict:
    return {dest: optional_int(raw.get(src), src) for dest, src in mapping.items()}


def innings_to_outs(value) -> int | None:
    """MLB innings notation: 5.2 = five innings and two outs, NOT 5.2 innings."""
    if value is None:
        return None
    if type(value) is int and value >= 0:
        return 3 * value
    if not isinstance(value, str):
        raise FeedError(f"Invalid inningsPitched: {value!r}")
    parts = value.split(".")
    if len(parts) not in (1, 2) or not parts[0].isdigit() or (
        len(parts) == 2 and parts[1] not in {"0", "1", "2"}
    ):
        raise FeedError(f"Invalid inningsPitched: {value!r}")
    return 3 * int(parts[0]) + (int(parts[1]) if len(parts) == 2 else 0)


def pitching_stats(raw: dict) -> dict:
    row = stats(raw, PITCH_FIELDS)
    outs = optional_int(raw.get("outs"), "pitching outs")
    from_ip = innings_to_outs(raw.get("inningsPitched"))
    if outs is not None and from_ip is not None and outs != from_ip:
        raise FeedError("Pitching outs disagree with inningsPitched")
    row["outs_recorded"] = outs if outs is not None else from_ip
    return row


def optional_id(obj: dict, key: str) -> int | None:
    val = object_at(obj, key).get("id")
    return None if val is None else require_int(val, key, 1)


def source_player_id(key, player: dict) -> int:
    person = object_at(player, "person")
    pid = person.get("id")
    key_id = int(key[2:]) if isinstance(key, str) and key.startswith("ID") and key[2:].isdigit() else None
    result = require_int(pid if pid is not None else key_id, "boxscore player id", 1)
    if key_id is not None and key_id != result:
        raise FeedError("Boxscore player key and person.id disagree")
    return result


def batting_order(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    return require_int(value, "battingOrder")


def list_ids(value, field: str) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise FeedError(f"Invalid {field} list")
    ids = [require_int(x, field, 1) for x in value]
    if len(ids) != len(set(ids)):
        raise FeedError(f"Duplicate player in {field} list")
    return ids


@dataclass(frozen=True)
class GameContext:
    game_pk: int
    home_team_id: int
    away_team_id: int
    home_runs: int
    away_runs: int
    venue_id: int | None


@dataclass(frozen=True)
class Boxscore:
    teams: list[dict]
    players: list[dict]
    venues: list[dict]
    team_stats: list[dict]
    batters: list[dict]
    pitchers: list[dict]


def reconcile_sum(rows: list[dict], key: str, expected: int | None, label: str):
    # A missing player statistic isn't zero. Only compare complete subsets.
    if expected is not None and rows and all(row[key] is not None for row in rows):
        actual = sum(row[key] for row in rows)
        if actual != expected:
            raise FeedError(f"{label}: player sum {actual} disagrees with team total {expected}")


def parse_boxscore(payload: bytes, context: GameContext) -> Boxscore:
    try:
        feed = json.loads(payload)
    except (ValueError, UnicodeError) as exc:
        raise FeedError("Invalid JSON game feed") from exc
    if not isinstance(feed, dict):
        raise FeedError("Expected game feed object")
    gd, live = object_at(feed, "gameData"), object_at(feed, "liveData")
    meta = object_at(gd, "game")
    if feed.get("gamePk", meta.get("pk")) != context.game_pk or meta.get("pk", context.game_pk) != context.game_pk:
        raise FeedError("Feed game differs from canonical game")
    if not is_final(object_at(gd, "status")):
        raise FeedError("Only final games can be materialized")
    gd_teams = object_at(gd, "teams")
    official = object_at(object_at(live, "boxscore"), "teams")
    line = object_at(object_at(live, "linescore"), "teams")
    player_data = object_at(gd, "players")
    teams, players, venues, team_stats, batters, pitchers = [], [], [], [], [], []
    venue = object_at(gd, "venue")
    if venue.get("id") != context.venue_id:
        raise FeedError("Venue differs from canonical game")
    if context.venue_id is not None:
        loc = object_at(venue, "location")
        venues.append({"venue_id": context.venue_id, "venue_name": optional_text(venue.get("name")),
                       "city": optional_text(loc.get("city")), "state": optional_text(loc.get("state")),
                       "country": optional_text(loc.get("country"))})
    for side, tid, own_runs, opp_runs in (
        ("home", context.home_team_id, context.home_runs, context.away_runs),
        ("away", context.away_team_id, context.away_runs, context.home_runs),
    ):
        team = object_at(gd_teams, side)
        if team.get("id") != tid or object_at(line, side).get("runs") != own_runs:
            raise FeedError(f"{side} canonical team/score mismatch")
        bx = object_at(official, side)
        embedded = object_at(bx, "team")
        if embedded.get("id", tid) != tid:
            raise FeedError(f"{side} embedded boxscore team id mismatch")
        totals = object_at(bx, "teamStats")
        batting = stats(object_at(totals, "batting"), BAT_FIELDS)
        pitching = pitching_stats(object_at(totals, "pitching"))
        if batting["runs"] != own_runs:
            raise FeedError(f"{side} official batting runs missing or disagree with final score")
        if pitching["runs"] is not None and pitching["runs"] != opp_runs:
            raise FeedError(f"{side} official pitching runs disagree with opponent score")
        team_stats.append({"team_id": tid, "side": side,
                           **{f"bat_{k}": v for k, v in batting.items()},
                           **{f"pitch_{k}": v for k, v in pitching.items()}})
        teams.append({"team_id": tid, "team_name": optional_text(team.get("name", embedded.get("name"))),
                      "abbreviation": optional_text(team.get("abbreviation")),
                      "league_id": optional_id(team, "league"),
                      "division_id": optional_id(team, "division")})
        roster = bx.get("players")
        if not isinstance(roster, dict) or not roster:
            raise FeedError(f"{side} boxscore player map missing")
        appearances = list_ids(bx.get("pitchers"), "pitchers")
        batter_ids = list_ids(bx.get("batters"), "batters")
        seen = set()
        side_batters, side_pitchers = [], []
        for key, participant in roster.items():
            if not isinstance(participant, dict):
                raise FeedError("Invalid boxscore player")
            pid = source_player_id(key, participant)
            if pid in seen:
                raise FeedError("Duplicate boxscore player")
            seen.add(pid)
            bio = object_at(player_data, f"ID{pid}")
            person = object_at(participant, "person")
            if bio.get("id", pid) != pid:
                raise FeedError("gameData player id mismatch")
            players.append({"team_id": tid, "player_id": pid,
                            "full_name": optional_text(person.get("fullName") or bio.get("fullName")),
                            "position_code": optional_text(object_at(participant, "position").get("code")),
                            "primary_position_code": optional_text(object_at(bio, "primaryPosition").get("code")),
                            "bat_side": optional_text(object_at(bio, "batSide").get("code")),
                            "pitch_hand": optional_text(object_at(bio, "pitchHand").get("code")),
                            "batting_order": batting_order(participant.get("battingOrder")),
                            "pitcher_sequence": appearances.index(pid)+1 if pid in appearances else None})
            pstats = object_at(participant, "stats")
            bat = object_at(pstats, "batting")
            pit = object_at(pstats, "pitching")
            if bat:
                side_batters.append({"team_id": tid,"player_id":pid, **stats(bat, BAT_FIELDS)})
            if pit:
                side_pitchers.append({"team_id": tid,"player_id":pid, **pitching_stats(pit)})
        if not set(appearances).issubset(seen) or not set(batter_ids).issubset(seen):
            raise FeedError("Boxscore participation list references missing player")
        if not set(appearances).issubset({p["player_id"] for p in side_pitchers}):
            raise FeedError("Listed pitcher has no official pitching stats")
        if not side_batters or not side_pitchers:
            raise FeedError(f"{side} missing batter or pitcher boxscore facts")
        for field in ("runs", "hits", "at_bats", "home_runs"):
            reconcile_sum(side_batters, field, batting[field], f"{side} batting {field}")
        for field in ("outs_recorded", "runs", "hits", "strikeouts"):
            reconcile_sum(side_pitchers, field, pitching[field], f"{side} pitching {field}")
        batters.extend(side_batters)
        pitchers.extend(side_pitchers)
    return Boxscore(teams, players, venues, team_stats, batters, pitchers)
