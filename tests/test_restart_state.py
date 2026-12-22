"""12/22 审核修复：盘中重启后的状态恢复、收不完整走势不开仓、静默断线。"""
import asyncio
import datetime as dt
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402
import flow_pulse_live as fpl  # noqa: E402
import flow_stream  # noqa: E402
import stream_hub  # noqa: E402
from config import SystemConfig, et_datetime  # noqa: E402
from detector import SignalDetector  # noqa: E402
from tests.test_baseline import CLIFF_CELLS, DAY, REJECT_PATH, payload  # noqa: E402

UTC = dt.timezone.utc


def engine():
    cfg = SystemConfig.load(None)
    return B.BaselineEngine(cfg, None, SignalDetector(cfg, []), B.BaselineTrader(cfg))


def feed(eng, i, s):
    t = et_datetime(DAY, "10:00") + dt.timedelta(minutes=5 * i)
    eng.on_snapshot("TEST", payload(s, CLIFF_CELLS, t=t), t + dt.timedelta(minutes=5), frame_t=t)


class FramesTest(unittest.TestCase):
    def test_restart_gives_same_context_and_signal(self):
        full = engine()
        for i, s in enumerate(REJECT_PATH):
            feed(full, i, s)
        a = engine()
        k = len(REJECT_PATH) - 1
        for i, s in enumerate(REJECT_PATH[:k]):
            feed(a, i, s)
        a.pending = {}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "frames.pkl")
            a.judge.save_frames(p)
            b = engine()
            self.assertEqual(b.judge.load_frames(p, DAY), 1)
            self.assertEqual(engine().judge.load_frames(p, DAY + dt.timedelta(days=1)), 0)   # 别的日期不用
        feed(b, k, REJECT_PATH[k])
        self.assertEqual(B.context(b.judge.frames["TEST"]), B.context(full.judge.frames["TEST"]))
        self.assertEqual({t: s.describe() for t, s in b.pending.items()},
                         {t: s.describe() for t, s in full.pending.items()})
        self.assertTrue(full.pending)

    def test_missing_file(self):
        self.assertEqual(engine().judge.load_frames("/nonexistent/x.pkl", DAY), 0)

    def test_incomplete_day_blocks_entry(self):
        for limit, want in ((et_datetime(DAY, "09:50"), False), (et_datetime(DAY, "10:00"), True), (None, True)):
            e = engine()
            e.first_frame_by = limit
            for i, s in enumerate(REJECT_PATH):
                feed(e, i, s)
            self.assertEqual(bool(e.pending), want, limit)


def flow_row(agg, t, ticker="SPX", prem=60000):
    return {"aggregate_id": agg, "kind": "order", "leg_count": 0, "ticker": ticker, "right": "C", "side": "at_ask",
            "min_strike_usd": 7300, "premium_usd": prem, "contracts": 10, "expiration": "2026-12-21", "occurred_at": t.isoformat()}


class FlowPulseRestoreTest(unittest.TestCase):
    def test_restore(self):
        now = dt.datetime(2026, 12, 21, 17, 23, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as d:
            raw = os.path.join(d, "raw.jsonl")
            rows = [flow_row("old", now - dt.timedelta(minutes=20)), flow_row("a", now - dt.timedelta(minutes=9)),
                    flow_row("a", now - dt.timedelta(minutes=9), prem=90000), flow_row("spy", now, "SPY"),
                    flow_row("live", now - dt.timedelta(minutes=1), prem=50000)]
            with open(raw, "w") as f:
                f.write("".join(json.dumps({"recv": "x", "row": r}) + "\n" for r in rows) + '{"recv": "半行')
            x = fpl.FlowPulseLive(dt.date(2026, 12, 21), out_dir=d)
            x.on_flow_rows([flow_row("live", now, prem=70000)])
            with open(x.events_path, "w") as f:
                f.write(json.dumps({"time": "2026-12-21T12:20:00-05:00", "state": "TREND_IGNITION", "direction": "CALL"}) + "\n")
            self.assertEqual(x.restore(raw, now), (1, 1))
            self.assertEqual(sorted(x.flows), ["a", "live"])
            self.assertEqual((x.flows["a"].premium_usd, x.flows["live"].premium_usd), (90000, 70000))
            self.assertEqual(x.engine._emitted, {("TREND_IGNITION", "CALL"): dt.datetime(2026, 12, 21, 17, 20, tzinfo=UTC).timestamp()})
            self.assertEqual(fpl.FlowPulseLive(dt.date(2026, 12, 22), out_dir=d).restore(raw + "x", now), (0, 0))

    def test_rest_bars_drop_forming_bar(self):
        bars = [{"bar_at": f"2026-12-21T15:0{m}:00Z", "close_usd": 7300 + m, "high_usd": 7310, "low_usd": 7290} for m in range(3)]
        yhs = types.SimpleNamespace(get=lambda *a: {"data": {"bars": bars}})
        x = fpl.FlowPulseLive(dt.date(2026, 12, 21), out_dir="/tmp", yhs_client=yhs)
        x.refresh_rest(dt.datetime(2026, 12, 21, 15, 2, 30, tzinfo=UTC))     # 15:02 这根还在走
        self.assertEqual([b.close for b in x.rest_bars], [7300, 7301])


class SilentWS:
    """连上后一条消息都不发、也不断开。"""
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def recv(self): await asyncio.sleep(3600)
    async def send(self, m): pass
    async def close(self, *a): pass


class SilentStreamTest(unittest.TestCase):
    def test_timeouts(self):
        ws = types.SimpleNamespace(connect=lambda *a, **k: SilentWS())
        hub = stream_hub.Hub(upstream_url="ws://x")
        with mock.patch.object(stream_hub, "UP_SILENT_S", 0.05):
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(asyncio.wait_for(hub._upstream_session(ws), 5))
        self.assertFalse(hub.up_connected)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(flow_stream, "RAW_DIR", d), \
                mock.patch.object(flow_stream, "SILENT_S", 0.05), \
                mock.patch.object(flow_stream, "fetch_token", lambda cfg: {"token": "t"}):
            rec = flow_stream.FlowRecorder(SystemConfig(), day=dt.date(2026, 12, 21))
            t0 = asyncio.new_event_loop().time()
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(asyncio.wait_for(rec._session(ws), 5))
            self.assertLess(asyncio.new_event_loop().time() - t0, 3)


if __name__ == "__main__":
    unittest.main()
