"""Qullamaggie 选股引擎（qulla_setups.py / qulla_scan.py）。不联网。
python3 -m unittest tests.test_qulla_setups -v

data/qulla_examples.json 是他文章里示例股票的真实日线（Moomoo 前复权）：改参数后这里必须仍然全过，
否则说明引擎已经不认识他本人举的例子了。LAZR 2020、AMTD 1999 两个例子 Moomoo 没有历史数据，没法测。
CVNA 2020 是用户 2026-12-30 给的图（"surfing the 20d"、越收越紧），日线取自 Yahoo（已按 1 拆 5 复权）。"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import qulla_scan as scan   # noqa: E402
import qulla_setups as qs   # noqa: E402
from config import et_datetime   # noqa: E402
from qulla_report import render   # noqa: E402
from qulla_setups import Bar   # noqa: E402

with open(os.path.join(ROOT, "tests", "data", "qulla_examples.json")) as _f:
    EX = {k: [Bar(*x) for x in v] for k, v in json.load(_f).items()}


def upto(sym: str, day: int) -> list[Bar]:
    out = [b for b in EX[sym] if b.date <= day]
    assert out[-1].date == day, (sym, day)
    return out


class HisExamples(unittest.TestCase):
    def test_breakouts(self):
        for sym, day in (("TSLA", 20200529), ("TSLA", 20200601), ("MNKD", 20130510), ("AXON", 20040109)):
            h, why = qs.detect_breakout(upto(sym, day))
            self.assertIsNotNone(h, f"{sym} {day}: {why}")
            self.assertEqual(h.status, "triggered", f"{sym} {day}")

    def test_ready_the_day_before(self):
        """选股引擎的用处在这里：突破前一天晚上就要出现在名单里。"""
        for sym, day in (("MNKD", 20130509), ("AXON", 20040108), ("TSLA", 20200528)):
            h, why = qs.detect_breakout(upto(sym, day))
            self.assertIsNotNone(h, f"{sym} {day}: {why}")
            self.assertEqual(h.status, "ready", f"{sym} {day}")

    def test_narrow_pivot_cvna(self):
        """用户给的图上两个箭头：前一晚就要给出窄区突破位（图上约 96 和 122，拆股后除以 5），原突破位不变。"""
        for day, narrow, pivot in ((20200601, 96.0, 103.5), (20200630, 121.7, 131.9)):
            h, why = qs.detect_breakout(upto("CVNA", day))
            self.assertIsNotNone(h, why)
            self.assertAlmostEqual(h.metrics["narrow"] * 5, narrow, 0)
            self.assertAlmostEqual(h.metrics["pivot"] * 5, pivot, 0)
            self.assertTrue(any(n.startswith("窄区突破位") for n in h.notes))
        self.assertNotIn("narrow", qs.detect_breakout(upto("CVNA", 20200528))[0].metrics)          # 前一天刚大幅回落，还不窄

    def test_episodic_pivots(self):
        for sym, day in (("NVDA", 20161111), ("NVDA", 20170510), ("FSLR", 20071108), ("BB", 20040630)):
            h, why = qs.detect_ep(upto(sym, day))
            self.assertIsNotNone(h, f"{sym} {day}: {why}")
            self.assertEqual((h.status, h.metrics["ep_date"]), ("new", day))

    def test_not_an_ep(self):
        """原文："the stock gapped up slightly but sold off. This is not an EP." """
        self.assertIsNone(qs.detect_ep(upto("NVDA", 20170210))[0])

    def test_sideways_four_months_counts_as_quiet(self):
        self.assertTrue(qs.detect_ep(upto("NVDA", 20170510))[0].metrics["quiet"])
        self.assertFalse(qs.detect_ep(upto("FSLR", 20071108))[0].metrics["quiet"])

    def test_parabolic(self):
        h, _ = qs.detect_parabolic_short(upto("AIG", 20090828), 4e9)
        self.assertEqual((h.status, h.metrics["streak"]), ("running", 9))
        self.assertEqual(qs.detect_parabolic_short(upto("AIG", 20090831), 4e9)[0].status, "cracked")
        self.assertIsNotNone(qs.detect_parabolic_long(upto("GBTC", 20171221), 3e9)[0])   # 他 12/22 开盘进，前一晚就要在名单里
        self.assertIsNone(qs.detect_parabolic_long(upto("GBTC", 20171222), 3e9)[0])      # 当天已经弹了 72%

    def test_small_cap_needs_300_percent(self):
        self.assertIsNone(qs.detect_parabolic_short(upto("AIG", 20090828), 5e8)[0])      # +148%：小市值不够
        self.assertIsNone(qs.detect_parabolic_short(upto("AIG", 20090828), None)[0])     # 市值未知按严的算


def series(closes, rng=0.05, vol=1e6, start=1):
    """按收盘价造日线：振幅固定，开盘 = 前收。"""
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        hi, lo = max(prev, c) * (1 + rng / 2), min(prev, c) * (1 - rng / 2)
        out.append(Bar(start + i, prev, hi, lo, c, vol))
        prev = c
    return out


class Volume(unittest.TestCase):
    def test_narrow_pivot_needs_tight_and_dry_and_lower(self):
        base = [Bar(i, 100, 106, 97, 100, 1000) for i in range(57)]
        w = lambda h, lo, v: base + [Bar(57 + i, 100, h, lo, 100, v) for i in range(3)]   # noqa: E731
        n = qs.narrow_pivot(w(102, 98, 500), 106, 0.05)
        self.assertEqual(n["narrow"], 102)
        self.assertAlmostEqual(n["narrow_rng"], 1 - 98 / 102)
        self.assertEqual(qs.narrow_pivot(w(102, 96, 500), 106, 0.05), {})       # 三天振幅超过 1 × ADR
        self.assertEqual(qs.narrow_pivot(w(102, 98, 900), 106, 0.05), {})       # 没缩量
        self.assertEqual(qs.narrow_pivot(w(106, 102, 500), 106, 0.05), {})      # 和原突破位一样高，没有意义

    def test_day_share(self):
        xs = [qs.day_share(m) for m in range(1, 391)]
        self.assertEqual(xs, sorted(xs))
        self.assertAlmostEqual(xs[-1], 1.0)
        self.assertTrue(0.05 < qs.day_share(20) < 0.08)
        self.assertEqual((qs.day_share(0), qs.day_share(391)), (None, None))

    def test_volume_text(self):
        self.assertEqual([qs.volume_text(x) for x in (0.7, 1.2, 1.5)], ["没放量（0.7 倍）", "量 1.2 倍", "放量 1.5 倍"])


class Gates(unittest.TestCase):
    def test_no_lookahead(self):
        """突破日的平台必须只用突破日之前的数据：改动之后的 K 线不影响突破位。"""
        a = qs.detect_breakout(upto("TSLA", 20200601))[0].metrics["pivot"]
        b = qs.detect_breakout(upto("TSLA", 20200529))[0].metrics["pivot"]
        self.assertEqual(a, b)

    def test_steady_uptrend_is_not_a_base(self):
        self.assertIsNone(qs.detect_breakout(series([10 * 1.01 ** i for i in range(120)]))[0])

    def test_failed_breakout_is_dropped(self):
        bars = upto("MNKD", 20130510)
        last = bars[-1]
        back = Bar(20130513, 21.0, 21.2, 19.3, 19.5, 1e6)      # 第二天跌回突破位下方
        self.assertEqual(qs.detect_breakout(bars)[0].status, "triggered")
        h = qs.detect_breakout(bars + [back])[0]
        self.assertTrue(h is None or h.status != "triggered")
        self.assertGreater(last.c, back.c)

    def test_stop_wider_than_adr_is_flagged(self):
        bars = upto("AXON", 20040109)
        t = bars[-1]
        wide = bars[:-1] + [t._replace(l=t.l * 0.93)]
        self.assertTrue(any("按原文规则不做" in n for n in qs.detect_breakout(wide)[0].notes))

    def test_ep_needs_volume_and_hold(self):
        bars = upto("NVDA", 20170510)
        t = bars[-1]
        v20 = sum(b.v for b in bars[-21:-1]) / 20
        self.assertIsNone(qs.detect_ep(bars[:-1] + [t._replace(v=v20 * 2)])[0])
        self.assertIsNone(qs.detect_ep(bars + [Bar(20170511, 2.9, 2.9, 2.6, 2.7, t.v)])[0])    # 收盘跌破当天低点

    def test_buyout_is_not_an_ep(self):
        bars = upto("NVDA", 20170510)
        o = bars[-2].c * 1.4
        self.assertIsNone(qs.detect_ep(bars[:-1] + [Bar(20170510, o, o * 1.004, o * 0.998, o, bars[-1].v)])[0])

    def test_pinned_price_is_not_a_base(self):
        bars = upto("AXON", 20040108)
        c = bars[-8].c
        flat = [Bar(b.date, c, c * 1.003, c * 0.997, c, b.v) for b in bars[-7:]]
        self.assertEqual(qs.detect_breakout(bars[:-7] + flat), (None, "价格钉死，疑似被收购"))

    def test_regime(self):
        self.assertTrue(qs.market_regime(series([100 + i for i in range(40)]))["ok"])
        self.assertFalse(qs.market_regime(series([140 - i for i in range(40)]))["ok"])


def row(code, **chg):
    r = {"code": code, "name": code, "price": 10.0, "mktcap": 1e9, "turnover20": 1e9, "volume20": 2e7, "adv": 5e7,
         "eps_growth": None, "rev_growth": None}
    return {**r, **{f"chg{d}": chg.get(f"chg{d}", 0.0) for d in scan.CHG_DAYS}}


class ScanPlumbing(unittest.TestCase):
    def test_top_two_percent_per_window(self):
        univ = [row(f"US.S{i}", chg21=i / 100, chg63=-i / 100) for i in range(200)]
        lead = scan.rank_leaders(univ, 0.02)
        self.assertEqual({c for c, w in lead.items() if 21 in w}, {f"US.S{i}" for i in range(196, 200)})
        self.assertEqual({c for c, w in lead.items() if 63 in w}, {f"US.S{i}" for i in range(4)})

    def test_pick_routes(self):
        univ = [row(f"US.S{i}") for i in range(100)] + [
            row("US.GAP", chg3=0.12, chg4=0.12, chg5=0.12),                       # 三天前单日 +12%
            row("US.DRIFT", chg1=0.02, chg2=0.04, chg3=0.06, chg4=0.08, chg5=0.10),  # 慢慢涨上来的，没有跳空
            row("US.RUN", chg1=0.05, chg2=0.10, chg3=0.15, chg4=0.15, chg5=0.15, chg10=1.9),
            row("US.CRASH", chg4=-0.5, chg5=-0.5)]
        w = scan.pick(univ, ("ep", "parabolic"))
        self.assertEqual(w, {"US.GAP": {"ep"}, "US.RUN": {"parabolic"}, "US.CRASH": {"parabolic"}})

    def test_last_session(self):
        mon = dt.date(2026, 12, 28)
        self.assertEqual(scan.last_session(et_datetime(mon, "08:00")), (dt.date(2026, 12, 24), False))   # 盘前 → 上一交易日
        self.assertEqual(scan.last_session(et_datetime(mon, "11:00")), (mon, True))
        self.assertEqual(scan.last_session(et_datetime(mon, "16:10")), (mon, True))
        self.assertEqual(scan.last_session(et_datetime(mon, "16:20")), (mon, False))
        self.assertEqual(scan.last_session(et_datetime(dt.date(2026, 12, 25), "12:00")), (dt.date(2026, 12, 24), False))

    def test_takeover(self):
        for code, name, title in (
                ("US.ZS", "Zscaler", "CrowdStrike(CRWD.US)拟439亿美元收购Zscaler(ZS.US) 跻身网络安全史上最大交易之列"),
                ("US.ZS", "Zscaler", "Press Release: Sadis & Goldberg Investigates Merger of Zscaler (ZS) With CrowdStrike Holdings (CRWD)"),
                ("US.CARS", "Cars.com", "Capital One to Acquire Cars.com in $993 Million All-Cash Deal"),
                ("US.CRTO", "Criteo", "大摩：AppLovin拟收购Criteo助电商推广加速一年以上")):
            self.assertEqual(scan.takeover(code, name, [title])[0], "target", title)
        for code, name, title in (
                ("US.ENOV", "Enovis Corp", "Enovis将收购ECential Robotics"),                     # 它是买方
                ("US.WING", "Wingstop", "某基金收购Wingstop 5%股份"),                             # 买股份不是收购公司
                ("US.S", "SentinelOne", "S&P 500 成分股调整，某公司拟收购Splunk"),
                ("US.CRWD", "CrowdStrike", "CrowdStrike收购Zscaler")):
            self.assertIsNone(scan.takeover(code, name, [title]), title)
        self.assertEqual(scan.takeover("US.ZS", "Zscaler", ["CrowdStrike-Zscaler Reported Merger Talks"])[0], "mention")

    def test_news_error_is_not_no_news(self):
        class Client:
            calls = 0

            def get(self, path, params=None):
                self.calls += 1
                raise scan.MoomooError("ret_code=-5")
        d = scan.Data.__new__(scan.Data)
        d.c, d.pace = Client(), scan.collections.defaultdict(scan.Pacer)
        old, scan.time.sleep = scan.time.sleep, lambda s: None
        try:
            with self.assertRaises(scan.MoomooError):
                d.search_news("US.CRML", 5)
        finally:
            scan.time.sleep = old
        self.assertEqual(d.c.calls, 3)

    def test_watchlist_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as f:
            f.write("# 说明\nNTSK\n s  # 备注\n\nNTSK\n")
            f.flush()
            self.assertEqual(scan.load_watchlist(f.name), ["US.NTSK", "US.S"])
        self.assertEqual(scan.load_watchlist("/nonexistent"), [])

    def test_track_reports_state_change(self):
        ready, fired = upto("AXON", 20040108), upto("AXON", 20040109)
        day = fired[-1].date
        w, stale = scan.track(["US.AXON", "US.OLD"], {"US.AXON": {"name": "Axon"}}, {}, {"US.AXON": fired, "US.OLD": ready}, day)
        self.assertEqual((w["state"], w["prev"]), ("突破·已突破", "突破·临近触发"))
        self.assertAlmostEqual(w["metrics"]["dist"], w["metrics"]["high"] / fired[-1].c - 1)
        self.assertIsNone(stale["metrics"])                       # 没有当天日线的不能拿旧数据当今天
        self.assertIn("没检测", stale["state"])

    def test_premarket_when(self):
        self.assertEqual(scan.premarket_when(et_datetime(dt.date(2026, 12, 28), "08:30")), "12-28 08:30 ET")
        for d, hm, old in ((28, "22:35", "12-28"), (29, "03:00", "12-28"), (27, "12:00", "12-24")):   # 盘后、凌晨、周日
            self.assertIn(f"{old} 盘前的旧数据", scan.premarket_when(et_datetime(dt.date(2026, 12, d), hm)))

    def test_guess_next_earnings(self):
        days = ["2025-11-19", "2026-02-26", "2026-05-21", "2026-08-27", "2026-11-18"]
        self.assertEqual(scan.guess_next_earnings(days, "2026-12-28"), "2027-02-25")
        self.assertIsNone(scan.guess_next_earnings([], "2026-12-28"))

    def test_pacer(self):
        t = [0.0]
        p = scan.Pacer(3, 60, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
        for _ in range(7):
            p.wait()
        self.assertGreaterEqual(t[0], 120)

    def test_cache_only_after_close(self):
        class FakeClient:
            calls = 0

            def cur_kline(self, symbol, num, ktype, autype):
                self.calls += 1
                return [{"date": 20261228, "open_price": 1, "high_price": 2, "low_price": 1, "close_price": 2, "volume": 5}]
        with tempfile.TemporaryDirectory() as tmp:
            for hhmm, want in (("11:00", 2), ("17:00", 1)):
                c = FakeClient()
                d = scan.Data(client=c, cache_dir=tmp, now=et_datetime(dt.date(2026, 12, 28), hhmm))
                self.assertEqual(d.bars("US.X"), d.bars("US.X"))
                self.assertEqual(c.calls, want, hhmm)

    def test_report_escapes(self):
        out = render({"picks": [], "x": "</script><b>"})
        self.assertNotIn("</script><b>", out)


if __name__ == "__main__":
    unittest.main()
