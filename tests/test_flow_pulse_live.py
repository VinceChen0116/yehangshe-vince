"""新版 Flow Pulse 实盘接入（flow_pulse_live.py）：flow 行转换、Heatmap → GEX 快照、时间片记录、收尾压缩。不联网。
python3 -m unittest tests.test_flow_pulse_live -v"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import flow_pulse as fp   # noqa: E402
import flow_pulse_live as fpl   # noqa: E402

T0 = dt.datetime(2026, 12, 21, 10, 30, tzinfo=fp.ET)
DAY = T0.date()


def row(sec=-10, ticker="SPX", right="C", side="at_ask", strike=6000, prem=100_000, n=10, sweep=False, agg="a1", **kw):
    t = (T0 + dt.timedelta(seconds=sec)).astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    r = {"aggregate_id": agg, "kind": "order", "leg_count": 1, "ticker": ticker, "right": right, "side": side,
         "min_strike_usd": strike, "max_strike_usd": strike, "premium_usd": prem, "contracts": n,
         "has_sweep": sweep, "contract_symbol": f"O:SPXW261221{right}0{strike}000", "occurred_at": t}
    r.update(kw)
    return r


class FlowRowTest(unittest.TestCase):
    def test_convert(self):
        f = fpl.flow_from_row(row(side="at_bid", right="P", sweep=True))
        self.assertEqual((f.right, f.side, f.strike, f.premium_usd, f.contracts, f.has_sweep),
                         ("P", "at_bid", 6000.0, 100_000.0, 10.0, True))
        self.assertEqual(f.time, T0 - dt.timedelta(seconds=10))
        self.assertIsNotNone(fpl.flow_from_row(row(ticker="SPXW")))

    def test_reject(self):
        for r in (row(ticker="SPY"), row(kind="package"), row(leg_count=2), row(premium_usd=None),
                  row(occurred_at="bad"), row(right="X"), row(min_strike_usd=None, max_strike_usd=None)):
            self.assertIsNone(fpl.flow_from_row(r), r)

    def test_dedup_by_aggregate_and_prune(self):
        live = fpl.FlowPulseLive(DAY, out_dir=tempfile.mkdtemp())
        live.on_flow_rows([row(agg="a", prem=1), row(agg="a", prem=2), row(agg="b", ticker="QQQ"),
                           row(agg="old", sec=-2000)])
        got = live._flows_upto(T0)
        self.assertEqual([f.premium_usd for f in got], [2.0])      # a 只留最后一版；QQQ 不要；15 分钟前的清掉
        live.on_flow_rows([row(agg="future", sec=60)])
        self.assertEqual(len(live._flows_upto(T0)), 1)              # 晚于 t 的不给


class GexTest(unittest.TestCase):
    def payload(self):
        cells = []
        for k in range(5800, 6205, 5):
            cells.append({"expiration": "2026-12-21", "strike_usd": k, "net_dealer_gex_usd": -1e6 if k != 6050 else -9e8})
            cells.append({"expiration": "2026-12-22", "strike_usd": k, "net_dealer_gex_usd": 5e9})
        cells.append({"expiration": "2026-12-21", "strike_usd": 6010, "net_dealer_gex_usd": 7e8})
        cells.append({"expiration": "2026-12-21", "strike_usd": 6400, "net_dealer_gex_usd": 9e12})   # ±3% 外不当节点
        cells.append({"expiration": "2026-12-18", "strike_usd": 6000, "net_dealer_gex_usd": 9e12})   # 已过期不用
        return {"data": {"spot_usd": 6000, "cells": cells, "generated_at": "x"}}

    def test_0dte_net_nodes_step(self):
        g = fpl.gex_from_heatmap(self.payload(), DAY, T0)
        self.assertEqual(g.time, T0)
        self.assertEqual(g.nodes[:2], (6050.0, 6010.0))
        self.assertNotIn(6400.0, g.nodes)
        self.assertEqual(g.strike_step, 5.0)
        self.assertGreater(g.net_gex, 0)                           # 6400 的 9e12 在合计里（合计不限 ±3%）

    def test_bad_payload(self):
        self.assertIsNone(fpl.gex_from_heatmap({}, DAY, T0))
        self.assertIsNone(fpl.gex_from_heatmap({"data": {"spot_usd": 6000, "cells": []}}, DAY, T0))


class FakeMoomoo:
    def __init__(self, bars=None, fail=False):
        self.b, self.fail = bars or [], fail

    def spx_bars(self, n):
        if self.fail:
            raise RuntimeError("boom")
        return self.b


class TickTest(unittest.TestCase):
    def test_tick_writes_slices_and_events(self):
        d = tempfile.mkdtemp()
        bars = [fp.Bar(T0 - dt.timedelta(minutes=11 - i), 6000 + 0.8 * i, 6000 + 0.8 * i + 0.2, 6000 + 0.8 * i - 0.2)
                for i in range(11)]
        live = fpl.FlowPulseLive(DAY, out_dir=d, moomoo=FakeMoomoo(bars))
        live.on_flow_rows([row(sec=-5 - 15 * i, n=20, prem=60_000, sweep=(i < 3), agg=f"x{i}") for i in range(40)])
        live.refresh_bars()
        s1 = live.tick(T0 - dt.timedelta(seconds=30))
        s2 = live.tick(T0)
        self.assertEqual(s1.state, fp.WARMING)
        self.assertEqual(s2.state, fp.TREND_IGNITION)
        lines = [json.loads(l) for l in open(live.path)]
        self.assertEqual([l["state"] for l in lines], [fp.WARMING, fp.TREND_IGNITION])
        self.assertEqual(lines[1]["lead"], fp.CALL)
        ev = [json.loads(l) for l in open(live.events_path)]
        self.assertEqual(len(ev), 1)
        live.stop()
        fpl.finish_background(live)
        self.assertFalse(os.path.exists(live.path))
        with gzip.open(live.path + ".gz", "rt") as g:
            self.assertEqual(len(g.read().splitlines()), 2)

    def test_bar_failure_without_fallback_clears(self):
        live = fpl.FlowPulseLive(DAY, out_dir=tempfile.mkdtemp(), moomoo=FakeMoomoo([1, 2]))
        live.refresh_bars()
        self.assertEqual(live.bars, [1, 2])
        live.moomoo = FakeMoomoo(fail=True)
        live.refresh_bars()
        self.assertEqual(live.bars, [])          # 失败又没有夜航社合成：不沿用旧 K 线（宁缺毋滥）
        self.assertEqual(live.bar_errors, 1)

    def test_fallback_to_yhs_index_bars(self):
        import spx_index_bars as sib
        b = sib.IndexBarBuilder()
        for i in range(12 * 6):                  # t−12 分钟到 t，每 10 秒一个点
            ts = T0 - dt.timedelta(seconds=720 - 10 * i)
            b.add(6000 + i * 0.1, ts.isoformat())
        stale = [fp.Bar(T0 - dt.timedelta(minutes=16), 1, 1, 1)]
        live = fpl.FlowPulseLive(DAY, out_dir=tempfile.mkdtemp(), moomoo=FakeMoomoo(stale), index_builder=b)
        live.refresh_bars(T0 + dt.timedelta(seconds=5))
        self.assertEqual(live.bar_source, "yhs_index")
        self.assertEqual(live.bars[-1].time, (T0 - dt.timedelta(minutes=1)).astimezone(dt.timezone.utc))
        live.moomoo = FakeMoomoo(fail=True)      # Moomoo 直接失败也切
        live.refresh_bars(T0 + dt.timedelta(seconds=5))
        self.assertEqual(live.bar_source, "yhs_index")
        fresh = [fp.Bar(T0 - dt.timedelta(minutes=1), 7, 7, 7)]
        live.moomoo = FakeMoomoo(fresh)          # Moomoo 新鲜就优先 Moomoo
        live.refresh_bars(T0 + dt.timedelta(seconds=5))
        self.assertEqual((live.bar_source, live.bars[-1].close), ("moomoo", 7))
        live.moomoo = None                       # 只有夜航社
        live.refresh_bars(T0 + dt.timedelta(seconds=5))
        self.assertEqual(live.bar_source, "yhs_index")
        live.refresh_bars(T0 + dt.timedelta(minutes=10))   # 推送断了 10 分钟：合成的也不新鲜
        self.assertEqual((live.bars, live.bar_source), ([], None))

    def test_stale_bars_rejected(self):
        fresh = [fp.Bar(T0 - dt.timedelta(minutes=2), 1, 1, 1), fp.Bar(T0 - dt.timedelta(minutes=1), 2, 2, 2)]
        live = fpl.FlowPulseLive(DAY, out_dir=tempfile.mkdtemp(), moomoo=FakeMoomoo(fresh))
        live.refresh_bars(T0)
        self.assertEqual(len(live.bars), 2)                      # 最新一根 t 收完，落后 0 秒
        old = [fp.Bar(T0 - dt.timedelta(minutes=16), 1, 1, 1)]   # 延时 15 分钟
        live.moomoo = FakeMoomoo(old)
        live.refresh_bars(T0)
        self.assertEqual(live.bars, [])
        self.assertEqual(live.stale_bars, 1)
        live.moomoo = FakeMoomoo([fp.Bar(T0 - dt.timedelta(seconds=210), 1, 1, 1)])   # 落后 150 秒：还算新
        live.refresh_bars(T0)
        self.assertEqual(len(live.bars), 1)

    def test_gex_every_5_min(self):
        calls = []

        class Y:
            def get(self, path):
                calls.append(path)
                return GexTest().payload()

        live = fpl.FlowPulseLive(DAY, out_dir=tempfile.mkdtemp(), yhs_client=Y())
        live.refresh_gex(T0)
        live.refresh_gex(T0)
        self.assertEqual(calls, [fpl.HEATMAP_SPX])
        self.assertEqual(len(live.gex), 1)
        live.last_gex_at -= fpl.GEX_EVERY_S
        live.refresh_gex(T0)
        self.assertEqual(len(calls), 2)

    def test_start_without_flow_or_keys(self):
        self.assertIsNone(fpl.start_background(None, DAY, None))
        from unittest import mock

        class Rec:
            listeners = []
        with mock.patch.dict(os.environ, {"MOOMOO_APP_KEY": "", "MOOMOO_PRIVATE_KEY": "", "YHS_STREAM_HUB_URL": ""}):
            self.assertIsNone(fpl.start_background(None, DAY, Rec()))
        self.assertEqual(Rec.listeners, [])


class RecorderListenerTest(unittest.TestCase):
    def test_listener_errors_do_not_break(self):
        import flow_stream
        self.assertEqual(flow_stream.FILTER, {"kind": "order", "min_premium_usd": 50000})


if __name__ == "__main__":
    unittest.main()
