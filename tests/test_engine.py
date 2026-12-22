"""python -m unittest  (from the repository root)"""

import os
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import backtest  # noqa: E402
import chainlink  # noqa: E402
import engine  # noqa: E402
import odds  # noqa: E402

S = 1789876800  # a round start, 2026-09-20 04:00 UTC: 0.07 fee
S_NEW = 1795219200  # 2026-11-21 00:00 UTC, the first round at 0.05


def stream(rows):
    """rows: [(ts, value, lag_ms)]"""
    st = chainlink.Stream()
    for ts, v, lag in rows:
        st.ts.append(ts)
        st.recv.append(ts * 1000 + lag)
        st.v.append(v)
        if ts % 300 == 0:
            st.exact[ts] = repr(v)
    return st


def chain(values, lag=2000):
    """TWAP60 = price = values[sec] for each second of one round plus its end second."""
    rows = [(S + i, v, lag) for i, v in enumerate(values)]
    st = stream(rows)
    c = chainlink.Chainlink(["x"], [(S, S + 300)], {"twap60": st, "price": st})
    return c


def flat_then(move, at=1):
    """Strike 100000, BTC moves by `move` from second `at` and stays there through the end."""
    return [100000.0] * at + [100000.0 + move] * (301 - at)


class SeenAt(unittest.TestCase):
    def test_uses_only_rows_that_have_arrived(self):
        st = stream([(S, 1.0, 2500), (S + 1, 2.0, 2500), (S + 2, 3.0, 2500)])
        self.assertIsNone(st.seen_at(S + 2))  # row S arrives at S+2.5
        self.assertEqual(st.seen_at(S + 3), 1.0)
        self.assertEqual(st.seen_at(S + 5), 3.0)

    def test_stale_value_counts_as_missing(self):
        st = stream([(S, 1.0, 0)])
        self.assertEqual(st.seen_at(S + 10), 1.0)
        self.assertIsNone(st.seen_at(S + 11))


class Engine(unittest.TestCase):
    def rounds(self, buys, winner="Up", fee=True):
        return {S: {"winner": winner, "fee": fee, "buys": buys}}

    def run_one(self, params, buys, values, winner="Up", fee=True):
        return engine.run(params, chain(values), self.rounds(buys, winner, fee), [S])

    def test_buys_first_qualifying_print_and_charges_fee(self):
        p = {"prob_min": 0.8, "prob_max": 0.95, "move_min": 20, "elapsed_min": 180, "elapsed_max": 285}
        buys = [[170, 0, 0.85], [200, 0, 0.70], [210, 0, 0.88], [220, 0, 0.90]]
        r = self.run_one(p, buys, flat_then(30))
        self.assertEqual(len(r["trades"]), 1)
        t = r["trades"][0]
        self.assertEqual((t["elapsed"], t["side"], t["fill"]), (210, "Up", 0.89))
        shares = 10 / 0.89
        self.assertAlmostEqual(t["fee"], round(shares * 0.07 * 0.89 * 0.11, 4))
        self.assertAlmostEqual(t["pnl"], round(shares - 10 - shares * 0.07 * 0.89 * 0.11, 4))

    def test_fee_rate_changes_on_2026_11_20_at_2359_utc(self):
        self.assertEqual(engine.fee_rate(S), 0.07)
        self.assertEqual(engine.fee_rate(S_NEW - 300), 0.07)  # the 23:55 round
        self.assertEqual(engine.fee_rate(S_NEW), 0.05)

    def test_new_rounds_are_charged_the_new_rate(self):
        st = stream([(S_NEW + i, v, 2000) for i, v in enumerate(flat_then(30))])
        c = chainlink.Chainlink(["x"], [(S_NEW, S_NEW + 300)], {"twap60": st, "price": st})
        rounds = {S_NEW: {"winner": "Up", "fee": True, "buys": [[210, 0, 0.88]]}}
        t = engine.run({}, c, rounds, [S_NEW])["trades"][0]
        self.assertAlmostEqual(t["fee"], round(10 / 0.89 * 0.05 * 0.89 * 0.11, 4))

    def test_down_side_needs_btc_below_strike(self):
        p = {"prob_min": 0.8, "prob_max": 0.95, "move_min": 20, "elapsed_min": 0, "elapsed_max": 299}
        buys = [[100, 1, 0.9]]  # a Down print at 0.90: Down is the favorite
        self.assertEqual(self.run_one(p, buys, flat_then(30), "Down")["trades"], [])
        r = self.run_one(p, buys, flat_then(-30), "Down")
        self.assertTrue(r["trades"][0]["won"])

    def test_move_modes(self):
        base = {"prob_min": 0.5, "prob_max": 0.99, "move_min": 20, "elapsed_min": 0, "elapsed_max": 299}
        buys = [[100, 0, 0.6]]
        against = flat_then(-25)
        self.assertEqual(self.run_one({**base, "move_mode": "with"}, buys, against)["trades"], [])
        self.assertEqual(len(self.run_one({**base, "move_mode": "against"}, buys, against)["trades"]), 1)
        self.assertEqual(len(self.run_one({**base, "move_mode": "any"}, buys, against)["trades"]), 1)
        capped = {**base, "move_mode": "any", "move_max": 24}
        self.assertEqual(self.run_one(capped, buys, against)["trades"], [])

    def test_underdog_buys_the_cheaper_side_only(self):
        p = {"side": "underdog", "prob_min": 0.05, "prob_max": 0.3, "move_mode": "any", "move_min": 0,
             "elapsed_min": 0, "elapsed_max": 299}
        buys = [[50, 0, 0.8], [60, 1, 0.2]]
        r = self.run_one(p, buys, flat_then(10), "Up")
        self.assertEqual([(t["side"], t["won"]) for t in r["trades"]], [("Down", False)])

    def test_btc_not_yet_seen_blocks(self):
        p = {"prob_min": 0.5, "prob_max": 0.99, "move_mode": "any", "move_min": 0, "elapsed_min": 0, "elapsed_max": 299}
        # the start second's row arrives 3 s late, so at second 1 nobody knows the price to beat yet
        r = engine.run(p, chain(flat_then(0), lag=3000), self.rounds([[1, 0, 0.6]]), [S])
        self.assertEqual(r["trades"], [])
        self.assertEqual(r["skipped"]["btcData"], 1)

    def test_too_expensive_and_fee_free(self):
        p = {"prob_min": 0.9, "prob_max": 1, "move_mode": "any", "move_min": 0, "elapsed_min": 0, "elapsed_max": 299}
        # 0.99 + one 0.001 tick is past the 0.99 cap; 0.97 + 0.001 fills
        r = self.run_one(p, [[100, 0, 0.99], [101, 0, 0.97]], flat_then(50), fee=False)
        t = r["trades"][0]
        self.assertEqual((t["elapsed"], t["fill"], t["fee"]), (101, 0.971, 0.0))

    def test_settlement_check_uses_exact_twap(self):
        r = self.run_one({}, [], flat_then(5), winner="Up")
        self.assertEqual(r["settlement"], {"checked": 1, "agree": 1, "disagree": []})


def trade(sec, outcome="Up", price=0.5, side="BUY"):
    return {"timestamp": S + sec, "side": side, "outcome": outcome, "price": price}


class FetchBuys(unittest.TestCase):
    def fetch(self, pages):
        """Serve `pages` (newest trade first, as the API does) and return (buys, queries sent)."""
        queries = []

        def get(host, path):
            url = urllib.parse.urlsplit(path)
            self.assertEqual((host, url.path), (odds.DATA, "/v2/trades"))
            queries.append(dict(urllib.parse.parse_qsl(url.query)))
            i = len(queries) - 1
            return {"data": pages[i], "pagination": {"next_cursor": f"c+{i + 1}==" if i + 1 < len(pages) else None}}

        with mock.patch.object(odds, "_get", get):
            return odds.fetch_buys("0xabc", S), queries

    def test_follows_the_cursor_and_repeats_the_filters(self):
        # a short or empty page doesn't end the walk, only a missing cursor does
        buys, queries = self.fetch([[trade(20)], [], [trade(10, "Down", 0.6)]])
        self.assertEqual(buys, [[10, 1, 0.6], [20, 0, 0.5]])
        filters = {"condition": "0xabc", "taker_only": "true", "side": "BUY", "limit": "1000"}
        self.assertEqual(queries, [filters, {**filters, "cursor": "c+1=="}, {**filters, "cursor": "c+2=="}])

    def test_keeps_the_highest_buy_per_second_inside_the_round(self):
        buys, _ = self.fetch([[trade(300), trade(299, price=0.9), trade(5, price=0.4), trade(5, price=0.45),
                               trade(5, price=0.8, side="SELL"), trade(4, outcome="?"), trade(0), trade(-1)]])
        self.assertEqual(buys, [[0, 0, 0.5], [5, 0, 0.45], [299, 0, 0.9]])

    def test_stops_once_a_page_reaches_back_before_the_round(self):
        buys, queries = self.fetch([[trade(3), trade(-2)], [trade(-9)]])
        self.assertEqual((buys, len(queries)), ([[3, 0, 0.5]], 1))

    def test_requests_stay_under_the_documented_limit(self):
        self.assertLess(10 / odds.MIN_GAP, 300)
        clock = [100.0]
        with mock.patch.object(odds.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(odds.time, "sleep") as sleep:
            pacer = odds.Pacer(0.5)
            for _ in range(3):
                pacer.wait()
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 1.0])

    def test_retry_waits_as_long_as_the_server_asks(self):
        self.assertEqual(odds._retry_delay("7", 0), 7)
        self.assertEqual(odds._retry_delay(None, 2), 2)


class Sample(unittest.TestCase):
    def test_sample_hour_runs_offline_and_matches_polymarket(self):
        pipe = backtest.Pipeline(tempfile.mkdtemp(), tempfile.mkdtemp())
        res = pipe.run({}, None, None, True, lambda *a: None)
        self.assertEqual(res["summary"]["rounds"], 12)
        self.assertEqual(res["settlement"], {"checked": 12, "agree": 12, "disagree": []})
        self.assertEqual(res["summary"]["trades"], 9)

    def test_empty_data_dir_asks_to_buy(self):
        with self.assertRaises(chainlink.DataMissing) as cm:
            chainlink.load(tempfile.mkdtemp(), "2026-09-01", "2026-09-02")
        self.assertEqual(cm.exception.code, "no_data")
        self.assertIn("polyticktape.com", cm.exception.to_dict()["buyUrl"])

    def test_missing_day_is_listed(self):
        d = tempfile.mkdtemp()
        for s in ("price", "twap60"):
            open(os.path.join(d, f"btc-{s}-2026-09-01.jsonl.gz"), "wb").close()
        with self.assertRaises(chainlink.DataMissing) as cm:
            chainlink.load(d, "2026-09-01", "2026-09-02")
        self.assertEqual(cm.exception.missing, ["btc-twap60-2026-09-02.jsonl.gz", "btc-price-2026-09-02.jsonl.gz"])

    def test_cache_round_trip(self):
        d = tempfile.mkdtemp()
        rounds = {S: {"winner": "Up", "fee": True, "buys": [[1, 0, 0.5]]}}
        odds._write_cache(os.path.join(d, "odds-2026-09-20.json.gz"), rounds)
        self.assertEqual(odds.load([S], [d], fetch=False), rounds)


if __name__ == "__main__":
    unittest.main()
