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
        self.assertEqual(qh.summary_text(out)[1:], ["突破里，进场时放量（≥ 1.5 倍）：进场 1 笔，已了结 0 笔。", "突破里，进场时没放量：进场 1 笔，已了结 0 笔。"])
        both = [{**t, "kind": k, "status": "closed", "r": -1.0} for t in out[:1] for k in ("breakout", "narrow")]      # 同一只两边都进场：各算各的
        self.assertEqual(qh.summary_text(both)[2:], [f"{k}里，进场时放量（≥ 1.5 倍）：进场 1 笔，已了结 1 笔，赚钱 0 笔，平均 -1.00R。" for k in ("突破", "窄区突破")])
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
            def names(self, codes): return {c: () for c in codes}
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

    def premarket(self, rows):
        """rows：[(代码, 行业, 自己的新闻, 并购标题)]；行业新闻固定有一条铜的。"""
        class D:
            calls = []
            def earnings_days(self, code): return []
            def headline(self, code, day, names=()):
                n = news[code]
                if n == "error":
                    raise OSError("x")
                return n
            def deal_titles(self, code, *a): return deals[code]
            def sector_headline(self, ind, codes, day):
                self.calls.append((ind, codes))
                return {"title": "美国上调精炼铜进口关税", "noise": False, "sector": ind} if ind == "铜" else None
        news, deals = {c: n for c, _, n, _ in rows}, {c: t for c, _, _, t in rows}
        d, out = D(), [{"code": c, "name": "Zscaler", "prior_3m": 0.0} for c, *_ in rows]
        for r, (_, ind, _, _) in zip(out, rows):
            scan.premarket_check(d, r, flat(30), ind, 20270131)
        scan.premarket_judge(d, out, 20270131)
        return out, d.calls

    def test_premarket_check(self):
        go = lambda news, titles=(): self.premarket([("US.ZS", "软件基础设施", news, list(titles))])[0][0]["worth"]   # noqa: E731
        self.assertTrue(go({"title": "盈利大超预期", "noise": False}))
        self.assertFalse(go(None))
        self.assertFalse(go("error"))
        self.assertFalse(go({"title": "美股收盘", "noise": True}))
        self.assertFalse(go({"title": "x", "noise": False}, ["Capital One to Acquire Zscaler in All-Cash Deal"]))

    def test_sector_news(self):
        """2026-12-31：FCX、TGB、IE 因为精炼铜关税一起跳空，按公司搜都搜不到。"""
        own = {"title": "Ivanhoe Electric 获批", "noise": False}
        rows, calls = self.premarket([("US.FCX", "铜", None, []), ("US.TGB", "铜", {"title": "美股异动", "noise": True}, []), ("US.IE", "铜", own, []),
                                      ("US.BAD", "铜", "error", []), ("US.X", "黄金", None, []), ("US.DEAL", "铜", None, ["X to Acquire Zscaler in All-Cash Deal"])])
        self.assertEqual([(r["code"][3:], r["worth"]) for r in rows], [("FCX", True), ("TGB", True), ("IE", True), ("BAD", False), ("X", False), ("DEAL", False)])
        self.assertEqual((calls[-1][0], len(calls)), ("铜", 1))                         # 黄金只有一只，不搜
        self.assertIn("消息是整个行业的（铜，FCX、TGB、IE", rows[0]["notes"][0])
        self.assertEqual((rows[2]["news"], rows[2]["notes"]), (own, []))                # 自己有消息的不换
        keep = [{**r, "gap": 0.1, "price": 1, "pm_vol_ratio": 0.1, "eps_growth": None, "rev_growth": None} for r in rows]
        self.assertEqual([r["sector"] for r in scan.premarket_history(keep, 20270131)], ["铜", "铜", "", "", "", "铜"])
        rows, calls = self.premarket([("US.FCX", "铜", None, []), ("US.TGB", "铜", None, [])])
        self.assertEqual(([r["worth"] for r in rows], calls), ([False, False], []))     # 不到 3 只不算行业消息

    def test_sector_news_after_close(self):
        """收盘名单也一样，按跳空那天分组：不同天的不算一起跳空。"""
        class D:
            def industries(self, codes): return {c: "铜" for c in codes}
            def names(self, codes): return {c: () for c in codes}
            def earnings_days(self, code): return []
            def deal_titles(self, *a): return []
            def headline(self, code, day, names): return None if code in names else {"title": "英文名取不到时也要用中文名去对", "noise": False}
            def sector_headline(self, ind, codes, day): return {"title": "精炼铜关税", "noise": False, "sector": ind}
        pk = lambda c, d: {"code": c, "name": c, "bars": [], "hit": Hit("ep", "new", 1.0, 20261231, {"ep_date": d, "eps_growth": None, "rev_growth": None}, [])}   # noqa: E731
        xs = [pk("US.A", 20261231), pk("US.B", 20261231), pk("US.C", 20261231), pk("US.D", 20261230)]
        scan.enrich(D(), xs)
        self.assertEqual([(x["news"] or {}).get("title") for x in xs], ["精炼铜关税"] * 3 + [None])
        self.assertEqual([x["hit"].notes[-1][:8] for x in xs], ["消息是整个行业的"] * 3 + ["没查到财报或新闻"])

    def test_sector_headline_needs_a_tagged_stock(self):
        d, t = scan.Data.__new__(scan.Data), et_datetime(dt.date(2026, 12, 30), "21:00").timestamp() * 1000
        tag = lambda *c: "".join(f'<a stocksymbol="{x}.US" href="">x</a>' for x in c)   # noqa: E731
        items = [("铜价大涨", "", 0), ("美国上调精炼铜进口关税", tag("FCX", "SCCO", ".DJI"), 2), ("铜矿股疯涨", tag("FCX"), 9), ("关税落地", tag("FCX", "TGB"), 1),
                 ("美股异动 | 铜矿股普涨", tag("FCX", "TGB"), 1)]
        d.search_news = lambda kw, n, kind="ALL": [{"title": a, "content": b, "news_type": "FLASH", "publish_time": t + c} for a, b, c in items]
        x = d.sector_headline("铜", ["US.FCX", "US.TGB", "US.IE"], 20261231)
        self.assertEqual((x["title"], x["sector"], x["noise"]), ("美国上调精炼铜进口关税", "铜", False))
        self.assertIsNone(d.sector_headline("铜", ["US.HBM", "US.TGBX", "US.IE"], 20261231))      # 没标到这几只就当没有

    def test_mentions(self):
        """都是 2026-12 的真实标题。"""
        tag = lambda *c: "".join(f'<a stocksymbol="{x}.US">' for x in c)   # noqa: E731
        for want, tick, names, title, body in (
                (False, "SA", ("Seabridge Gold",), "LOCALIZA RENT A CAR SA SPON ADR EA REPR 1 ORD BRL0.00は2027年1月4日に1株特別配当金を支払う予定", tag("LZRFY")),
                (True, "SA", ("Seabridge Gold",), "Seabridge Gold股价周三为何飙升？", ""),
                (True, "FCX", ("Freeport-McMoRan", "麦克莫兰铜金"), "Freeport-McMoRan Up Nearly 14%, on Pace for Largest Percent Increase Since April 2025", ""),
                (True, "FCX", ("Freeport-McMoRan", "麦克莫兰铜金"), "麦克莫兰铜金 | 8-K：重大事件", ""),
                (True, "AMD", ("Advanced Micro Devices",), "AMD Raises Guidance", ""), (False, "AMD", ("Advanced Micro Devices",), "AMD Raises Guidance", tag("NVDA")),
                (False, "HBM", ("Hudbay Minerals",), "韩国龙仁市长：龙仁生产的HBM将在10月左右出口全球", ""),
                (True, "JEM", ("x",), "707 Cayman Holdings（纳斯达克：JEM）与Lingcrest Ltd.签署非约束性", ""),
                (True, "IE", ("Ivanhoe Electric",), "艾芬豪电气(IE.US)手中美国最顶级新铜矿成“香饽饽”", ""),
                (False, "GAP", ("Gap",), "Mind the gap: futures slide", ""), (True, "GAP", ("Gap",), "Gap raises outlook", "")):
            self.assertEqual(scan.mentions({"title": title, "content": body}, tick, names), want, title)

    def test_headline_skips_market_recaps(self):
        day, d = dt.date(2026, 12, 28), scan.Data.__new__(scan.Data)
        t = et_datetime(day, "08:00").timestamp() * 1000
        recap = ["美股收盘 | 三大指数集体收跌；USA Rare Earth升逾13%", "USA Rare Earth期权聚焦：12月28日成交23.03万张", "USA Rare Earth Option Alert: Mar 19 $14 Calls",
                 "成交额TOP20｜英伟达尾盘转涨", "美股异动 | 稀土概念股普涨", "Biggest Stock Movers Monday: USAR", "Why Is USA Rare Earth (USAR) Stock Up Today?",
                 "USA Rare Earth Up Nearly 14%, on Pace for Largest Percent Increase", "USA Rare Earth To Go Ex-Dividend", "US$856k Of Sales By USA Rare Earth Insiders"]
        items = [{"title": x, "news_type": "POST", "publish_time": t} for x in recap]
        d.search_news = lambda kw, n, kind="ALL": items if kind == "POST" else []      # 不限类型时公告会把文章挤掉
        go = lambda: d.headline("US.USAR", 20261228, ("USA Rare Earth",))   # noqa: E731
        self.assertTrue(go()["noise"])
        self.assertIsNone(d.headline("US.ZZZZ", 20261228, ("别的公司",)))                # 都不是它的新闻
        items.append({"title": "USA Rare Earth 获国防部 5 亿美元合同", "news_type": "FLASH", "publish_time": t})
        self.assertEqual((go()["title"], go()["noise"]), (items[-1]["title"], False))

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
