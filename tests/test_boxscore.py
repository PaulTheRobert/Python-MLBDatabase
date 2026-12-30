import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mlb_engine.boxscore import GameContext, innings_to_outs, parse_boxscore
from mlb_engine.boxscore_store import (TABLES, expected_counts, materialize_batch, read_verified,
                                       row_values)
from mlb_engine.normalize import FeedError
from mlb_engine import db
from test_foundation import PAYLOAD

TEST_GAME = 999000103
CONTEXT = GameContext(TEST_GAME,137,119,1,0,2395)


def fixture():
    f = json.loads(PAYLOAD)
    f["gamePk"] = f["gameData"]["game"]["pk"] = TEST_GAME
    gd = f["gameData"]
    gd["teams"]["home"].update({"name":"Synthetic Home","abbreviation":"HOM","league":{"id":104}})
    gd["teams"]["away"].update({"name":"Synthetic Away","abbreviation":"AWY","league":{"id":104}})
    gd["venue"].update({"name":"Synthetic Park","location":{"city":"Example","state":"CA"}})
    gd["players"] = {}
    bx = f["liveData"]["boxscore"]["teams"]
    for side, tid, batter, pitcher, score, other in (
        ("home",137,10004,10001,1,0),("away",119,10002,10003,0,1)
    ):
        batting = {"plateAppearances":4,"atBats":4,"runs":score,"hits":score,
                   "homeRuns":score,"strikeOuts":1}
        # Team earned-runs need not equal sum of individual pitcher ER.
        pitching = {"inningsPitched":"8.2","outs":26,"runs":other,"earnedRuns":0,"hits":other,
                    "strikeOuts":4,"baseOnBalls":2}
        bx[side] = {
            "team":{"id":tid},
            "teamStats":{"batting":batting,"pitching":pitching},
            "players":{
                f"ID{batter}":{"person":{"id":batter,"fullName":"Fixture Batter"},
                              "position":{"code":"7"},"battingOrder":"100","stats":{"batting":batting}},
                f"ID{pitcher}":{"person":{"id":pitcher,"fullName":"Fixture Pitcher"},
                               "position":{"code":"1"},
                               "stats":{"pitching":{**pitching,"gamesStarted":1,
                                                   "numberOfPitches":95,"earnedRuns":other}}},
            },
            "batters":[batter],"pitchers":[pitcher],
        }
        gd["players"][f"ID{batter}"]={"id":batter,"batSide":{"code":"L"}}
        gd["players"][f"ID{pitcher}"]={"id":pitcher,"pitchHand":{"code":"R"}}
    return f


def payload(f=None):
    return json.dumps(f if f is not None else fixture()).encode()


class BoxscoreTests(unittest.TestCase):
    def test_official_grains_and_row_contract(self):
        rows = parse_boxscore(payload(), CONTEXT)
        self.assertEqual(expected_counts(rows), {"team_count":2,"player_count":4,"venue_count":1,
                                                "batter_count":2,"pitcher_count":2})
        self.assertEqual(rows.pitchers[0]["outs_recorded"],26)
        self.assertEqual(rows.pitchers[0]["number_of_pitches"],95)
        self.assertEqual(rows.players[1]["pitcher_sequence"],1)
        self.assertEqual(rows.players[0]["batting_order"],100)
        self.assertIsNone(rows.batters[0]["walks"])
        self.assertEqual(rows.batters[0]["runs"],1)
        for (table, cols), values in row_values(TEST_GAME, "a"*64, rows):
            self.assertTrue(all(len(v)==len(cols) for v in values))
        self.assertEqual(len(list(row_values(TEST_GAME,"a"*64,rows))),6)

    def test_innings_not_decimal(self):
        self.assertEqual(innings_to_outs("5.2"),17)
        self.assertEqual(innings_to_outs("0.1"),1)
        self.assertEqual(innings_to_outs("0.0"),0)
        self.assertIsNone(innings_to_outs(None))
        for bad in ("1.3","-1.0",4.2,True):
            with self.assertRaises(FeedError):
                innings_to_outs(bad)

    def test_team_run_mismatch(self):
        f=fixture()
        f["liveData"]["boxscore"]["teams"]["home"]["teamStats"]["batting"]["runs"]=2
        with self.assertRaisesRegex(FeedError,"official batting runs"):
            parse_boxscore(payload(f), CONTEXT)

    def test_player_sum_mismatch(self):
        f=fixture()
        f["liveData"]["boxscore"]["teams"]["home"]["players"]["ID10004"]["stats"]["batting"] = {"runs":4}
        with self.assertRaisesRegex(FeedError,"player sum"):
            parse_boxscore(payload(f), CONTEXT)

    def test_outs_disagree(self):
        f=fixture()
        f["liveData"]["boxscore"]["teams"]["home"]["players"]["ID10001"]["stats"]["pitching"]["outs"]=24
        with self.assertRaisesRegex(FeedError,"outs disagree"):
            parse_boxscore(payload(f), CONTEXT)

    def test_missing_pitcher_stats(self):
        f=fixture()
        f["liveData"]["boxscore"]["teams"]["home"]["players"]["ID10001"]["stats"]={}
        with self.assertRaisesRegex(FeedError,"Listed pitcher"):
            parse_boxscore(payload(f), CONTEXT)

    def test_missing_roster_rejected(self):
        f=fixture()
        f["liveData"]["boxscore"]["teams"]["home"]["players"]={}
        with self.assertRaisesRegex(FeedError,"player map missing"):
            parse_boxscore(payload(f), CONTEXT)

    def test_two_way_player_separate_facts(self):
        f=fixture()
        p=f["liveData"]["boxscore"]["teams"]["home"]["players"]["ID10001"]
        p["stats"]["batting"]={"runs":0,"hits":0,"atBats":0,"homeRuns":0}
        box=parse_boxscore(payload(f), CONTEXT)
        self.assertEqual(len(box.batters),3)
        self.assertEqual(len(box.pitchers),2)

    def test_stats_from_today_not_season_stats(self):
        f=fixture()
        f["liveData"]["boxscore"]["teams"]["home"]["players"]["ID10004"]["seasonStats"]={"batting":{"runs":999}}
        self.assertEqual(parse_boxscore(payload(f),CONTEXT).batters[0]["runs"],1)

    def test_venue_mismatch(self):
        f=fixture()
        f["gameData"]["venue"]["id"]=2
        with self.assertRaisesRegex(FeedError,"Venue differs"):
            parse_boxscore(payload(f),CONTEXT)

    def test_migration_column_contract_and_prior_revisions(self):
        path=Path(__file__).parents[1]/"src/mlb_engine/migrations/003_boxscores.sql"
        code=path.read_text()
        for table, attr, cols in TABLES:
            batch=next(x for x in db.split_batches(code) if f"CREATE TABLE [baseball].[{table}]" in x)
            for col in ("game_pk","payload_sha256",*cols):
                self.assertIn(f"[{col}]",batch)
        self.assertIn("x.payload_sha256=g.payload_sha256",code)


class StoreTests(unittest.TestCase):
    def test_archive_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data=payload()
            digest=hashlib.sha256(data).hexdigest()
            (root/"fixture.json").write_bytes(data)
            self.assertEqual(read_verified(root,"fixture.json",digest,len(data)),data)
            with self.assertRaises(db.DatabaseError):
                read_verified(root,"fixture.json","a"*64,len(data))
            with self.assertRaises(db.DatabaseError):
                read_verified(root,"../fixture.json",digest,len(data))

    def test_batch_continues_after_failed_game(self):
        with patch("mlb_engine.boxscore_store.pending_games",return_value=[1,2,3]), patch(
            "mlb_engine.boxscore_store.materialize_game",side_effect=[
                {"disposition":"materialized"},FeedError("fixture"),{"disposition":"unchanged"}
            ]
        ):
            result=materialize_batch(Path("."),emit=Mock())
            self.assertEqual(result,{"attempted":3,"materialized":1,"unchanged":1,"failed":1,"failed_game_pks":[2]})


if __name__ == "__main__":
    unittest.main()
