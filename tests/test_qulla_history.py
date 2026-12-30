"""名单后续表现（qulla_history.py）和报告里的提示（qulla_scan.py）。不联网。
python3 -m unittest tests.test_qulla_history -v"""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import qulla_history as qh   # noqa: E402
import qulla_scan as scan   # noqa: E402
from config import et_datetime   # noqa: E402
from qulla_setups import Bar, Hit   # noqa: E402


def flat(n: int = 20, c: float = 100.0, start: int = 1) -> list[Bar]:
    return [Bar(20270100 + start + i, c, c + 1, c - 1, c, 1000) for i in range(n)]


def bar(day: int, o, h, l, c) -> Bar:   # noqa: E741
    return Bar(20270100 + day, o, h, l, c, 1000)


def ready(day: int = 20, level: float = 102.0, code: str = "US.A", adr: float = 0.05, ref: float = 100.0) -> dict:
    return {"day": 20270100 + day, "src": "close", "code": code, "setup": "breakout", "status": "ready", "ref_day": 20270100 + day,
            "ref_close": ref, "adr": adr, "level": level}


# 开盘区间 101 → 第三根升破 102，之前最低 100；之后没再跌破
FIRE = [Bar(0, 100.5, 101, 100, 100.8, 1), Bar(0, 100.8, 101.9, 100.7, 101.8, 1), Bar(0, 101.8, 103, 101.5, 102.9, 1), Bar(0, 103, 105, 102.5, 104.5, 1)]


def run(hist, daily, b5=FIRE, trades=(), data_day=20270131):
    calls = []

    def intraday(code, day):
        calls.append((code, day))
        return b5
    get = daily if callable(daily) else lambda code: daily
    return qh.evaluate(list(hist), list(trades), get, intraday, data_day), calls


class Enter(unittest.TestCase):
    def test_breaks_pivot_and_uses_low_of_day_so_far(self):
        e = qh.enter(FIRE, 102.0)
        self.assertEqual((e["entry"], e["stop"], e["low_after"]), (102.0, 100, 102.5))

    def test_gap_over_pivot_waits_for_opening_range_high(self):
        """跳空高开过了突破位：买的是开盘第一根 5 分钟的高点，不是突破位。"""
        self.assertEqual(qh.enter([Bar(0, 104, 105, 103.5, 104, 1), Bar(0, 104, 106, 104, 106, 1)], 102.0)["entry"], 105)
        self.assertIsNone(qh.enter([Bar(0, 104, 105, 103.5, 104, 1), Bar(0, 104, 104.9, 101, 101, 1)], 102.0))

    def test_bar_opening_above_the_trigger_fills_at_open(self):
        self.assertEqual(qh.enter([Bar(0, 100, 101, 100, 101, 1), Bar(0, 103, 104, 102.8, 104, 1)], 102.0)["entry"], 103)


class Evaluate(unittest.TestCase):
    def test_only_the_next_day_counts(self):
        """名单只给下一个交易日用：第二天没突破就作废，第三天才突破不算它的。"""
        bars = flat() + [bar(21, 100, 101.5, 99, 101, ), bar(22, 101, 110, 101, 109)]
        out, calls = run([ready()], bars)
        self.assertEqual([t["result"] for t in out], ["no_trigger"])
        self.assertEqual(calls, [])                                # 日线高点没过突破位，不用取 5 分钟线

    def test_nothing_before_the_next_session(self):
        self.assertEqual(run([ready()], flat(), data_day=20270120)[0], [])

    def test_exit_on_first_close_below_10_day(self):
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5), bar(22, 105, 111, 104, 110), bar(23, 110, 111, 101, 101.2)]
        (t,), _ = run([ready()], bars)
        self.assertEqual((t["entry"], t["stop"], t["status"], t["exit_day"]), (102.0, 100, "closed", 20270123))
        self.assertAlmostEqual(t["r"], (101.2 - 102) / 2, 2)
        self.assertIn("10 日线", t["why"])

    def test_stop_gap_fills_at_open(self):
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5), bar(22, 97, 98, 96, 97)]
        (t,), _ = run([ready()], bars)
        self.assertEqual((t["last"], t["r"], t["why"]), (97, -2.5, "碰到止损"))

    def test_same_day_stop(self):
        b5 = FIRE + [Bar(0, 104, 104, 99, 99.5, 1)]
        (t,), _ = run([ready()], flat() + [bar(21, 100.5, 105, 99, 99.5)], b5)
        self.assertEqual((t["status"], t["r"], t["exit_day"]), ("closed", -1.0, 20270121))

    def test_stop_wider_than_adr_is_not_taken(self):
        (t,), _ = run([ready(adr=0.015)], flat() + [bar(21, 100.5, 105, 100, 104.5)])
        self.assertEqual(t["result"], "wide")

    def test_open_trade_is_not_opened_twice_then_updates(self):
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5), bar(22, 105, 111, 104, 110)]
        first, _ = run([ready(), ready(21, 105.5, ref=104.5)], bars)
        self.assertEqual([t["result"] for t in first], ["trade", "held"])
        self.assertEqual(first[0]["status"], "open")
        again, calls = run([ready(), ready(21, 105.5, ref=104.5)], bars + [bar(23, 97, 98, 96, 97)], trades=first)
        self.assertEqual(calls, [])                                # 进场已定，不再取 5 分钟线
        self.assertEqual((again[0]["status"], again[0]["exit_day"], again[1]["result"]), ("closed", 20270123, "held"))

    def test_finished_ones_are_left_alone(self):
        bars = flat() + [bar(21, 100, 101.5, 99, 101)]
        done, _ = run([ready()], bars)

        def boom(code):
            raise AssertionError("有定论的不该再取数")
        self.assertEqual(run([ready()], boom, trades=done)[0], done)

    def test_missing_intraday_is_retried_not_estimated(self):
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5)]
        out, _ = run([ready()], bars, b5=[])
        self.assertEqual(out[0]["result"], "no_data")
        self.assertNotIn("r", out[0])
        self.assertEqual(run([ready()], bars, trades=out)[0][0]["result"], "trade")

    def test_split_after_listing(self):
        """1 拆 2 之后日线整体减半：R 不能变，价格仍按名单当时的口径记。"""
        half = lambda b: Bar(b.date, *(x / 2 for x in b[1:5]), b.v)   # noqa: E731
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5), bar(22, 105, 111, 104, 110), bar(23, 110, 111, 101, 101.2)]
        (a,), _ = run([ready()], bars)
        (b,), _ = run([ready()], [half(x) for x in bars], [half(x) for x in FIRE])
        self.assertEqual((a["entry"], a["last"], a["r"]), (b["entry"], b["last"], b["r"]))

    def test_premarket_uses_same_day_and_needs_gap_at_open(self):
        r = {"day": 20270121, "src": "premarket", "code": "US.E", "worth": True, "adr": 0.05, "level": None, "ref_day": 20270120, "ref_close": 100}
        b5 = [Bar(0, 112, 114, 111, 113, 1), Bar(0, 113, 118, 113, 117, 1)]
        (t,), _ = run([r], flat() + [bar(21, 112, 120, 111, 119)], b5)
        self.assertEqual((t["kind"], t["trade_day"], t["entry"], t["stop"], t["status"]), ("ep", 20270121, 114, 111, "open"))
        self.assertEqual(run([r], flat() + [bar(21, 106, 120, 105, 119)], b5)[0][0]["result"], "small_gap")
        self.assertEqual(run([{**r, "worth": False}], flat() + [bar(21, 112, 120, 111, 119)], b5)[0], [])

    def test_record_replaces_same_day(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, qh.HISTORY)
            qh.record([ready(20), ready(20, code="US.B")], f)
            qh.record([ready(21)], f)
            self.assertEqual([(r["day"], r["code"]) for r in qh.record([ready(20)], f)], [(20270120, "US.A"), (20270121, "US.A")])

    def test_summary_warns_on_small_sample(self):
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5), bar(22, 97, 98, 96, 97)]
        out, _ = run([ready()], bars)
        s = qh.summary_text(out)[0]
        self.assertIn("平均 -2.50R", s)
        self.assertIn("还不能下结论", s)


class Narrow(unittest.TestCase):
    """窄区突破位单独量，不影响原来的突破；进场时的量比只用来分开统计。"""
    BARS = flat() + [bar(21, 100.5, 105, 100, 104.5)]

    def test_tracked_apart_from_the_main_pivot(self):
        r = {**ready(level=104.0), "narrow": 102.0}
        out, _ = run([r, {**ready(code="US.B", level=110.0), "status": "building", "narrow": 102.0}, {**ready(code="US.C"), "status": "building"}], self.BARS, data_day=20270121)
        self.assertEqual([(t["code"], t["kind"], t["level"], t["result"], t.get("entry")) for t in out],
                         [("US.A", "breakout", 104.0, "trade", 104.0), ("US.A", "narrow", 102.0, "trade", 102.0), ("US.B", "narrow", 102.0, "trade", 102.0)])
        self.assertEqual([x.split("，")[0] for x in qh.summary_text(out)], ["突破：上名单 1 次", "窄区突破：上名单 2 次"])
        again, calls = run([r], self.BARS + [bar(22, 105, 106, 104, 105)], trades=out[:2])          # 接着跟踪，不重复取 5 分钟线
        self.assertEqual((len(again), calls), (2, []))

    def test_volume_at_entry(self):
        """平时每天 1000 股；进场时开盘 15 分钟，平时约成交 5%。"""
        def b5(v):
            return [Bar(0, 100.5, 101, 100, 100.8, v), Bar(0, 100.8, 101.9, 100.7, 101.8, v), Bar(0, 101.8, 103, 101.5, 102.9, v)] + [Bar(0, 103, 105, 102.5, 104.5, 1)] * 75
        out = []
        for code, v in (("US.A", 40), ("US.B", 10)):
            (t,), _ = run([ready(code=code)], self.BARS, b5(v), data_day=20270121)
            self.assertAlmostEqual(t["rvol"], 3 * v / (1000 * qh.day_share(15)), 2)
            out.append(t)
        self.assertEqual(qh.summary_text(out)[1:], ["突破和窄区里，进场时放量（≥ 1.5 倍）：进场 1 笔，已了结 0 笔。", "突破和窄区里，进场时没放量：进场 1 笔，已了结 0 笔。"])
        self.assertIsNone(run([ready()], self.BARS, b5(10)[:42], data_day=20270121)[0][0]["rvol"])   # 半日市没有对照


class Hints(unittest.TestCase):
    def test_pullback_and_relative_strength(self):
        q = [Bar(20270101 + i, c, c, c, c, 1) for i, c in enumerate((90, 100, 95, 85, 92, 99, 96))]
        seg = scan.pullback(q)
        self.assertEqual((seg["from"], seg["to"]), (20270102, 20270104))
        self.assertAlmostEqual(seg["chg"], -0.15)
        self.assertAlmostEqual(scan.change_in([Bar(20270102, 1, 1, 1, 10, 1), Bar(20270104, 1, 1, 1, 11, 1)], seg), 0.10)
        self.assertIsNone(scan.change_in([Bar(20270104, 1, 1, 1, 11, 1)], seg))                     # 那时还没上市
        self.assertIsNone(scan.pullback([Bar(20270101 + i, c, c, c, c, 1) for i, c in enumerate((100, 98, 103))]))

    def test_themes_and_crowding(self):
        self.assertEqual([scan.theme(x) for x in ("应用软件", "软件基础设施", "餐厅", "")], ["软件", "软件", "餐厅", ""])
        pk = lambda c, s, t: {"code": f"US.{c}", "theme": t, "hit": Hit(s, "ready", 1.0, 1, {}, [])}   # noqa: E731
        c = scan.crowding([pk("A", "breakout", "软件"), pk("B", "breakout", "软件"), pk("C", "breakout", "软件"), pk("D", "breakout", "餐厅"),
                           pk("E", "ep", "软件")], {"US.A": "应用软件", "US.F": "半导体"})
        self.assertEqual((c["n"], c["crowded"]), (4, [("软件", ["A", "B", "C"])]))

    def notes(self, closes: tuple, earnings: list[str]) -> list[str]:
        class D:
            def industries(self, codes): return {c: "软件基础设施" for c in codes}
            def earnings_days(self, code): return earnings
            def deal_titles(self, *a): return []
        h = Hit("breakout", "ready", 1.0, 20261228, {"adr": 0.05}, [])
        x = {"code": "US.A", "name": "A", "hit": h, "bars": [Bar(20261224, 1, 1, 1, closes[0], 1), Bar(20261228, 1, 1, 1, closes[1], 1)]}
        scan.enrich(D(), [x])
        return h.notes

    def test_earnings_unknown_and_near(self):
        self.assertIn("查不到", self.notes((100, 101), [])[0])
        self.assertIn("3 天内不要买", self.notes((100, 101), ["2026-01-02"])[0])
        self.assertEqual(self.notes((100, 101), ["2026-02-26"]), [])

    def test_up_more_than_adr(self):
        self.assertIn("不追", self.notes((100, 106), ["2026-02-26"])[0])

    def test_far_guess_means_missing_records(self):
        self.assertIsNone(scan.guess_next_earnings(["2026-08-04"], "2026-12-28"))     # 刚上市：漏了一季，不能写成明年 8 月

    def test_premarket_check(self):
        class D:
            def __init__(self, news, titles): self.news, self.titles = news, titles
            def earnings_days(self, code): return []
            def headline(self, code, day): return self.news
            def deal_titles(self, *a): return self.titles
        def go(news, titles=()):
            r = {"code": "US.ZS", "name": "Zscaler", "prior_3m": 0.0}
            scan.premarket_check(D(news, list(titles)), r, flat(30), "软件基础设施", 20270131)
            return r
        self.assertTrue(go({"title": "盈利大超预期", "noise": False})["worth"])
        self.assertFalse(go(None)["worth"])
        self.assertFalse(go({"title": "美股收盘", "noise": True})["worth"])
        self.assertFalse(go({"title": "x", "noise": False}, ["Capital One to Acquire Zscaler in All-Cash Deal"])["worth"])

    def test_headline_skips_market_recaps(self):
        day, d = dt.date(2026, 12, 28), scan.Data.__new__(scan.Data)
        t = et_datetime(day, "08:00").timestamp() * 1000
        recap = ["美股收盘 | 三大指数集体收跌；USAR升逾13%", "USA Rare Earth期权聚焦：12月28日成交23.03万张", "USA Rare Earth Option Alert: Mar 19 $14 Calls",
                 "成交额TOP20｜英伟达尾盘转涨", "美股异动 | 稀土概念股普涨"]
        items = [{"title": x, "news_type": "POST", "publish_time": t} for x in recap]
        d.search_news = lambda kw, n: items
        self.assertTrue(d.headline("US.USAR", 20261228)["noise"])
        items.append({"title": "USA Rare Earth 获国防部 5 亿美元合同", "news_type": "FLASH", "publish_time": t})
        self.assertEqual((d.headline("US.USAR", 20261228)["title"], d.headline("US.USAR", 20261228)["noise"]), (items[-1]["title"], False))

    def test_report_sections(self):
        """同一份结果在 md 和网页数据里都要有后续表现；第一天还没有结果时也不能出错。"""
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5)]
        trades, _ = run([ready()], bars, data_day=20270121)
        for perf, want in ((trades, "进场 1（A）"), ([], "还没有结果")):
            self.assertTrue(any(want in x for x in scan.perf_lines(perf, 20270121)), scan.perf_lines(perf, 20270121))
        self.assertIn("| A | 突破 | 20270121 | 102.00 | 100.00 | 104.50 | +2.5% | +1.25 | 还拿着 |", scan.perf_md(trades, 20270121))

    def test_rank_split_in_summary(self):
        """放宽到前 6% 之后，前 2% 和 2% 以外要分开统计；没记排名的旧名单算前 2%。"""
        bars = flat() + [bar(21, 100.5, 105, 100, 104.5)]
        old, top, wide = ready(), {**ready(code="US.B"), "rank": 1.2}, {**ready(code="US.C"), "rank": 4.8}
        self.assertEqual(len(qh.summary_text(run([old, top], bars, data_day=20270121)[0])), 1)      # 没有 2% 以外的就不拆
        trades, _ = run([old, top, wide], bars, data_day=20270121)
        self.assertEqual([t["rank"] for t in trades], [None, 1.2, 4.8])
        txt = qh.summary_text(trades)
        self.assertEqual([x.split("，")[0] for x in txt], ["突破：上名单 3 次", "其中涨幅排名前 2%：上名单 2 次", "其中涨幅排名2% 以外：上名单 1 次"])

    def test_rank_text(self):
        self.assertEqual(scan.rank_text({"leader": {21: 7.0, 63: 4.84, 126: 5.1}}), "前 4.8%")
        self.assertEqual(scan.rank_text({"leader": {21: 0.04}}), "前 0.1%")
        self.assertEqual(scan.rank_text({"leader": {}}), "—")
        self.assertEqual(scan.TOP_PCT, 0.06)

    def test_empty_premarket_still_leaves_a_trace(self):
        rows = scan.premarket_history([], 20270121)
        self.assertEqual((len(rows), rows[0]["worth"]), (1, False))
        self.assertIn("0 只", scan.premarket_md([], scan.premarket_when(et_datetime(dt.date(2026, 12, 29), "08:47"))))


if __name__ == "__main__":
    unittest.main()
