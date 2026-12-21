"""夜航社 SPX index-price → 1 分钟 K 线（spx_index_bars.py）。不联网。
python3 -m unittest tests.test_spx_index_bars -v"""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spx_index_bars as sib   # noqa: E402

U = dt.timezone.utc
M = dt.datetime(2026, 12, 21, 15, 0, tzinfo=U)     # 10:00 ET


def at(s):
    return (M + dt.timedelta(seconds=s)).isoformat().replace("+00:00", "Z")


class BuilderTest(unittest.TestCase):
    def test_ohlc_and_completion(self):
        b = sib.IndexBarBuilder()
        for s, p in ((1, 6000), (20, 6005), (40, 5998), (59, 6002)):
            self.assertTrue(b.add(p, at(s)))
        # 这一分钟还没结束：不交出
        self.assertEqual(b.completed(M + dt.timedelta(seconds=59.5)), [])
        # 刚结束、下一分钟还没点：等 GRACE_S
        self.assertEqual(b.completed(M + dt.timedelta(seconds=61)), [])
        bars = b.completed(M + dt.timedelta(seconds=64))
        self.assertEqual(len(bars), 1)
        self.assertEqual((bars[0].time, bars[0].close, bars[0].high, bars[0].low), (M, 6002, 6005, 5998))
        # 下一分钟有点了：上一根立刻算收完
        b2 = sib.IndexBarBuilder()
        b2.add(1, at(30)); b2.add(2, at(61))
        self.assertEqual(len(b2.completed(M + dt.timedelta(seconds=61))), 1)

    def test_out_of_order_close_is_latest_timestamp(self):
        b = sib.IndexBarBuilder()
        b.add(10, at(50)); b.add(20, at(10))
        bar = b.completed(M + dt.timedelta(seconds=70))[0]
        self.assertEqual((bar.close, bar.high, bar.low), (10, 20, 10))

    def test_gap_minute_not_filled(self):
        b = sib.IndexBarBuilder()
        b.add(1, at(5)); b.add(3, at(125))
        bars = b.completed(M + dt.timedelta(seconds=200))
        self.assertEqual([x.time for x in bars], [M, M + dt.timedelta(minutes=2)])

    def test_bad_points_and_keep(self):
        b = sib.IndexBarBuilder(keep=3)
        self.assertFalse(b.add(None, at(1)))
        self.assertFalse(b.add(0, at(1)))
        self.assertFalse(b.add(1, "bad"))
        for i in range(6):
            b.add(100 + i, at(60 * i + 1))
        self.assertEqual(len(b.completed(M + dt.timedelta(minutes=10))), 3)
        self.assertTrue(b.add(5, 1797627600000))                     # 毫秒时间戳也行

    def test_on_message(self):
        b = sib.IndexBarBuilder()
        n = b.on_message({"type": "data", "channel": "index-price",
                          "rows": [{"ticker": "SPX", "index_points": 6001.5, "as_of": at(3)},
                                   {"ticker": "NDX", "index_points": 21000, "as_of": at(3)}]})
        self.assertEqual(n, 1)
        self.assertEqual(b.on_message({"type": "data", "channel": "option-quotes", "rows": []}), 0)

    def test_no_hub_no_feed(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"YHS_STREAM_HUB_URL": ""}):
            self.assertIsNone(sib.start_from_env())


if __name__ == "__main__":
    unittest.main()
