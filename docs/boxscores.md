# Official boxscores — milestone 2B

This layer is independent from the game/play/pitch loader. It uses the already
archived final game feed, not a new HTTP request or inferred scoring rules.

## Workflow

Apply migrations to the configured development database:

```powershell
.\.venv\Scripts\python.exe -m mlb_engine init-db
.\.venv\Scripts\python.exe -m mlb_engine materialize-boxscores --season 2026 --limit 10
.\.venv\Scripts\python.exe -m mlb_engine boxscore-status
```

Inspect the first ten games. If successful, process the remaining pending
games, up to 100 per invocation by default. The maximum batch is 2500.
Omit `--season` to include all loaded seasons; use `--game-pk 631377` to
target a single previously loaded game (including a completed revision).
Use the same archive directory as the original game loader (`MLB_RAW_DIR`,
or the global `--raw-dir` argument; default `data/raw`).

Each game is a separate atomic transaction; a failed game is rolled back and
reported with the game ID and sanitized error, and processing continues.
A nonzero exit code indicates one or more failures. A rerun selects pending
games and automatically revisits failed ones. Repeated failures can occupy
part of a bounded batch: investigate the game and correct the root cause
rather than endlessly rerunning. Coverage is relative to the **loaded games**,
not the entire MLB schedule.

## Warehouse grain

| Table | Grain (all revision-keyed by game_pk + payload_sha256) |
| --- | --- |
| GameBoxscoreRevision | One processed source revision, with load timestamp and reconciled counts |
| TeamGameSnapshot | One participating team |
| PlayerGameSnapshot | One player listed in a team's final boxscore roster |
| VenueGameSnapshot | One venue, when present |
| TeamBoxscore | One team's official game batting and pitching totals |
| BatterBoxscore | One player/team with an official game batting stats object |
| PitcherBoxscore | One player/team with an official game pitching stats object |

Game and player IDs come from MLB. These are snapshots embedded in the game
feed, not complete roster histories or slowly changing master dimensions.
A player can belong to both batting and pitching fact sets, and a roster
snapshot is not a guarantee that a player appeared in the game. In particular,
batting and pitching rows alone do not define starts or confirmed participation.
Batting order, pitcher sequence and gamesStarted are final-feed observations,
not pregame lineup confirmations.

Batting and pitching counts are sourced from liveData.boxscore.teams and
players' game `stats` objects, not `seasonStats` or pitch-event calculations.
Missing measures stay NULL, never zero. Pitching innings are stored as integer
outs (6.2 means 20 outs); use outs / 3.0 for fractional innings calculus.
Team score reconciles with canonical game. Selected additive player statistics
are checked against team totals when all participating fact rows have the
measure. Team earned runs need not equal player earned runs. The parser's
checks are not a substitute for independent official-source auditing.

## Revision behavior

The archive file path is confined to the archive root; size and SHA-256 are
verified before new materialization. Each game uses the same transaction lock
as the canonical ingestion process. A repeated source revision verifies stored
fact counts and performs no duplicate inserts. If ingestion changes a game's
canonical hash, the old boxscore rows remain available by hash but disappear
from current views until the new revision is materialized. No old revision
is removed when a new one is loaded. Existing-revision checks reconcile counts,
not every stored cell or archive file.

Normal analytical queries use the current views:

```sql
SELECT season, game_type, COUNT_BIG(*) AS games,
       SUM(CAST(materialized AS bigint)) AS materialized
FROM baseball.BoxscoreCoverage
GROUP BY season, game_type;

SELECT TOP (20) official_date, game_pk, team_id, player_id,
       games_started, outs_recorded, earned_runs, strikeouts, number_of_pitches
FROM baseball.PitcherGameStats
ORDER BY official_date DESC, game_pk, team_id, player_id;

SELECT TOP (20) official_date, game_pk, team_id, bat_runs, bat_hits,
       pitch_outs_recorded, pitch_earned_runs
FROM baseball.TeamGameStats
ORDER BY official_date DESC, game_pk, team_id;
```

Also available: BatterGameStats, CurrentPlayerGameSnapshot,
CurrentTeamGameSnapshot and CurrentVenueGameSnapshot. A historical correction
can change what today's views return. These postgame values must not be used
as features for the same game and do not establish what was knowable before
a historic game. Feature publication will need a separate timestamp/availability
contract, including suspended games, same-day games and historical revisions.

## Test scope

Offline tests use synthetic fixtures and mock persistence behavior. Real
MLB feed variations and SQL Server 2022 migration/transaction behavior
require a local smoke test. The opt-in SQL Server integration suite also tests
revision materialization and correction visibility in a disposable `_test`
database. This milestone does not yet build rolling features, capture pregame
availability, download odds, or train a predictive model.
