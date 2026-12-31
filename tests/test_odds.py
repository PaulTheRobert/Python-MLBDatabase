import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from mlb_engine import odds


def payload():
    return {"timestamp":"2024-07-01T15:55:00Z","data":[{"id":"synthetic-event",
            "sport_key":"baseball_mlb","home_team":"Example Home","away_team":"Example Away",
            "commence_time":"2024-07-01T22:00:00Z","bookmakers":[{"key":"synthetic-book",
            "last_update":"2024-07-01T15:54:00Z","markets":[{"key":"h2h","outcomes":[
                {"name":"Example Home","price":-120},{"name":"Example Away","price":110}]}]}]}]}


class OddsTests(unittest.TestCase):
    def setUp(self):
        self.request = odds.timestamp("2024-07-01T16:00:00Z")
        self.p = payload()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def normalized(self):
        return odds.normalize(json.dumps(self.p).encode(), self.request)

    def test_paired_snapshot(self):
        snapshot,quotes,rejects,count = self.normalized()
        self.assertEqual((count,len(quotes),len(rejects)),(1,1,0))
        self.assertEqual((quotes[0]["home_price_american"],quotes[0]["away_price_american"]),(-120,110))
        self.assertEqual(snapshot,"2024-07-01T15:55:00.000000Z")

    def test_future_and_stale_snapshot_rejected(self):
        for value in ("2024-07-01T16:01:00Z","2024-07-01T15:45:00Z"):
            self.p["timestamp"]=value
            with self.assertRaisesRegex(ValueError,"after request or too stale"):
                self.normalized()

    def test_started_event_not_eligible(self):
        self.p["data"][0]["commence_time"]="2024-07-01T15:59:00Z"
        _,quotes,rejects,_=self.normalized()
        self.assertFalse(quotes)
        self.assertEqual(rejects[0]["reason"],"not_pregame_at_requested_time")

    def test_missing_or_future_book_update_rejected(self):
        for update in (None,"2024-07-01T15:56:00Z","2024-07-01T14:00:00Z"):
            self.p["data"][0]["bookmakers"][0]["last_update"]=update
            _,quotes,rejects,_=self.normalized()
            self.assertFalse(quotes)
            self.assertEqual(len(rejects),1)

    def test_unpaired_or_invalid_prices_rejected(self):
        market=self.p["data"][0]["bookmakers"][0]["markets"][0]
        market["outcomes"][0]["price"]=0
        self.assertFalse(self.normalized()[1])
        market["outcomes"].pop()
        self.assertFalse(self.normalized()[1])

    def test_raw_archive_and_rejection_manifest_no_overwrite(self):
        raw=json.dumps(self.p).encode()
        dest=self.root/"snapshot"
        report=odds.archive(raw,self.request,dest)
        self.assertEqual(report["paired_quotes"],1)
        self.assertFalse(report["matched_to_mlb_games"])
        self.assertEqual((dest/"snapshot.json").read_bytes(),raw)
        self.assertEqual(report["artifacts"][0]["sha256"],hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(ValueError,"exists"):
            odds.archive(raw,self.request,dest)
        bad=odds.archive(b"{}",self.request,self.root/"invalid")
        self.assertEqual(bad["validation_status"],"invalid")

    @patch.dict("os.environ",{"MLB_ODDS_API_KEY":""})
    @patch("mlb_engine.odds.urlopen")
    def test_no_api_call_without_key(self, mock):
        with self.assertRaisesRegex(ValueError,"MLB_ODDS_API_KEY"):
            odds.fetch(self.request,self.root/"test")
        mock.assert_not_called()


if __name__=="__main__":
    unittest.main()
