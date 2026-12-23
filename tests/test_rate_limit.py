"""12/22 限频保护：等待期间照常盯仓、扫描不拖过一轮、过时信号不开、Flow Pulse 不被备用请求卡住。0 配额、不联网。"""
import datetime as dt
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402
import flow_pulse as fp  # noqa: E402
import flow_pulse_live as fpl  # noqa: E402
import main  # noqa: E402
import yhs_client  # noqa: E402
from config import SystemConfig, et_datetime  # noqa: E402
from tests.test_live_stream_loop import DAY, Clock, FakeAcc, FakePos, FakeStream  # noqa: E402
from tests.test_shadow_w import EngineSkipTest  # noqa: E402


class ClientWaitTest(unittest.TestCase):
    def client(self, **kw):
        c = yhs_client.YHSClient(SystemConfig(min_request_interval_s=0, **kw))
        t = [1000.0]
        def sl(s): t[0] += s
        for name, fn in (("monotonic", lambda: t[0]), ("time", lambda: t[0]), ("sleep", sl)):
            p = mock.patch.object(yhs_client.time, name, fn); p.start(); self.addCleanup(p.stop)
        return c, t

    def test_callback_every_second_and_errors_ignored(self):
        c, t = self.client()
        n = []
        c.on_wait = lambda: (n.append(t[0]), 1 / 0)
        c._sleep(4.5)
        self.assertEqual(len(n), 5)
        self.assertAlmostEqual(t[0], 1004.5)

    def test_low_remaining_wait_is_capped(self):
        for cap, want in ((61.0, 50.5), (5.0, 5.0)):
            c, t = self.client(rate_wait_cap_s=cap)
            c.rate_remaining, c.rate_reset_epoch = 0, t[0] + 50
            t0 = t[0]; c._throttle()
            self.assertAlmostEqual(t[0] - t0, want)


class SlowClient:
    """每个 Heatmap 请求被限频拖 wait 秒；等待期间按真实客户端的方式每秒回调 on_wait。"""
    quota_remaining = 99999
    def __init__(self, clock, wait): self.clock, self.wait, self.on_wait, self.calls, self.rest_in_wait = clock, wait, None, [], 0
    def get(self, path, params=None):
        self.calls.append((self.clock.t, path))
        if getattr(self, "_busy", False):
            self.rest_in_wait += 1
        if "heatmap" in path:
            self._busy = True
            for _ in range(self.wait):
                self.clock.sleep(1)
                if self.on_wait: self.on_wait()
            self._busy = False
            return {"data": {"session_date_et": DAY.isoformat()}}
        return {"data": {"quotes": []}}


class SlowScanTest(unittest.TestCase):
    def run_day(self, wait=60, stream_ok=True, n=20):
        cfg = SystemConfig.load(None)
        cfg.flow_stream_record, cfg.discord_heartbeat_min, cfg.force_close_time = False, 0, "10:10"
        clock = Clock(et_datetime(DAY, "09:20"))
        tick = [f"T{i}" for i in range(n)]
        accs = [FakeAcc(x, clock) for x in ("B", "S", "A")]
        for a in accs:
            a.cfg.intraday_rules, a.tickers = "baseline", set(tick)
            a.engine.flushes = []
            a.engine.flush = lambda now, _a=a: _a.engine.flushes.append(now)
            a.trader.open_for = lambda t: object() if t == "T7" else None      # T7 有持仓
        cl = SlowClient(clock, wait)
        with mock.patch.object(main, "et_now", clock.now), mock.patch.object(main.time, "sleep", clock.sleep), \
                mock.patch.object(main, "build_live_accounts", return_value=([mock.Mock(ticker=t) for t in tick], accs)), \
                mock.patch.object(main, "is_strict", return_value=False), mock.patch.object(main, "finish_day"), \
                mock.patch("quote_stream.start_background", return_value=FakeStream(stream_ok)), \
                mock.patch("quote_stream.stop_background"), tempfile.TemporaryDirectory() as d:
            cfg.trades_csv, cfg.data_dir = os.path.join(d, "trades_x.csv"), d
            main.run_live_day(cfg, cl, DAY, None)
        return accs, cl

    gaps = staticmethod(lambda m: [(y - x).total_seconds() for x, y in zip(m, m[1:])])

    def test_stream_marks_keep_30s_and_scan_restarts(self):
        (b, s, a), cl = self.run_day()
        self.assertLessEqual(max(self.gaps(b.engine.marks)), 32)       # 每只等 60 秒也照样约 30 秒盯一次
        self.assertEqual(len(b.engine.marks), len(s.engine.marks))
        self.assertLessEqual(max(self.gaps(a.engine.marks)), 125)      # REST 账户插队盯，不等整轮扫完
        self.assertLessEqual(max(self.gaps(b.engine.flushes)), 6 * 60 + 5)   # 原来要等 20 只全扫完（20 分钟）
        self.assertEqual(cl.rest_in_wait, 0)                           # 等待回调里没有再发请求
        self.assertIsNone(cl.on_wait)
        first = [p for t, p in cl.calls if "heatmap" in p][0]
        self.assertIn("/T7/", first)                                   # 有持仓的先扫

    def test_stream_down_uses_rest_during_scan(self):
        (b, _, _), cl = self.run_day(stream_ok=False)
        self.assertLessEqual(max(self.gaps(b.engine.marks)), 125)
        self.assertEqual(cl.rest_in_wait, 0)


class SameOpenQuoteTest(unittest.TestCase):
    def test_accounts_open_on_the_same_quote(self):
        """12/23 TSLA：B 1.26、S 1.28、W 1.30——同一信号必须按同一份报价开仓；期间盯仓仍用最新推送价。"""
        cfg = SystemConfig.load(None)
        cfg.flow_stream_record, cfg.discord_heartbeat_min, cfg.force_close_time = False, 0, "09:41"
        clock = Clock(et_datetime(DAY, "09:20"))
        accs = [FakeAcc(x, clock) for x in ("B", "S", "W")]
        n, got, live = [0], [], []
        class Stream(FakeStream):
            def get(self, sym):
                n[0] += 1
                return {"bid": 1.0, "ask": 1.0 + n[0] / 100, "mid": 1.0}
        for a in accs:
            a.engine.flush = lambda now, _a=a: got.append(_a.trader.quote_provider("O:NVDA261130C00150000")["ask"])
            a.engine.mark_open = lambda now, _a=a: live.append(_a.trader.quote_provider("O:NVDA261130C00150000")["ask"])
        with mock.patch.object(main, "et_now", clock.now), mock.patch.object(main.time, "sleep", clock.sleep), \
                mock.patch.object(main, "build_live_accounts", return_value=([mock.Mock(ticker="NVDA")], accs)), \
                mock.patch.object(main, "is_strict", return_value=False), mock.patch.object(main, "finish_day"), \
                mock.patch("quote_stream.start_background", return_value=Stream()), \
                mock.patch("quote_stream.stop_background"), tempfile.TemporaryDirectory() as d:
            cfg.trades_csv, cfg.data_dir = os.path.join(d, "trades_x.csv"), d
            main.run_live_day(cfg, SlowClient(clock, 1), DAY, None)
        rounds = [got[i:i + 3] for i in range(0, len(got), 3)]
        self.assertGreaterEqual(len(rounds), 2)
        self.assertTrue(all(len(set(r)) == 1 for r in rounds), rounds)
        self.assertEqual(len({r[0] for r in rounds}), len(rounds))       # 每轮重新读，不跨轮沿用
        self.assertGreater(len(set(live)), 3)                            # 盯仓不受影响


class StaleSignalTest(unittest.TestCase):
    def test_flush_skips_old_signal(self):
        for late, n in ((10, 1), (16, 0)):
            eng = EngineSkipTest().run_day(False, "STABLE")
            self.assertTrue(eng.pending)
            eng.trader.open_position = mock.Mock(return_value=None)
            eng.flush(eng._pending_frame["TEST"] + dt.timedelta(minutes=late))
            self.assertEqual(eng.trader.open_position.call_count, n, late)


class QuietOpenTest(unittest.TestCase):
    def test_nested_close_still_notifies(self):
        """开仓等报价时另一笔持仓平仓：平仓推送不能丢。"""
        tr = B.BaselineTrader(SystemConfig.load(None))
        tr.notifier = mock.Mock()
        seen = []
        def fake_open(self, client, sig, now):
            seen.append((self.notifier is not None, self._quiet_open)); return None
        with mock.patch.object(B.PaperTrader, "open_position", fake_open):
            tr.open_position(None, mock.Mock(spec=B.BaselineSignal), None)
        self.assertEqual(seen, [(True, True)])
        self.assertFalse(tr._quiet_open)


class FlowPulseNotBlockedTest(unittest.TestCase):
    T = dt.datetime(2026, 12, 22, 14, 21, 30, tzinfo=fp.ET)

    def bars(self):
        return [fp.Bar(self.T.replace(second=0) - dt.timedelta(minutes=k), 7300, 7301, 7299) for k in range(8, 0, -1)]

    def test_moomoo_ok_no_rest(self):
        yhs = mock.Mock()
        x = fpl.FlowPulseLive(self.T.date(), out_dir="/tmp", yhs_client=yhs, moomoo=types.SimpleNamespace(spx_bars=lambda n: self.bars()))
        x.refresh_bars(self.T, fetch_rest=True)
        self.assertEqual(x.bar_source, "moomoo")
        yhs.get.assert_not_called()

    def test_hung_requests_do_not_block(self):
        ev = threading.Event(); self.addCleanup(ev.set); calls = []
        yhs = types.SimpleNamespace(get=lambda *a: (calls.append(a), ev.wait(20), {})[-1])
        x = fpl.FlowPulseLive(self.T.date(), out_dir="/tmp", yhs_client=yhs, index_builder=mock.Mock(completed=lambda n: self.bars()))
        with mock.patch.object(fpl, "REST_WAIT_S", 0.05):
            t0 = time.time()
            for _ in range(3):
                x.refresh_bars(self.T, fetch_rest=True); x._bg("gex", x.refresh_gex, self.T)
        self.assertLess(time.time() - t0, 2)
        self.assertEqual(x.bar_source, "yhs_index")      # 备用请求卡住时用推送合成的
        self.assertEqual(len(calls), 2)                  # 每种请求同时最多一个在途


if __name__ == "__main__":
    unittest.main()
