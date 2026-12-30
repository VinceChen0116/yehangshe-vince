"""qulla_alert.py：盘中突破提醒的判断、去重和"不该推就不推"。"""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import qulla_alert as qa   # noqa: E402
import qulla_history as qh   # noqa: E402
import qulla_table as qt   # noqa: E402
from config import et_datetime   # noqa: E402
from qulla_setups import Bar, Hit   # noqa: E402

DAY = dt.date(2026, 12, 30)
NOW = et_datetime(DAY, "09:51")


def row(code="US.A", kind="ready", level=100.0, base_len=15, **kw) -> dict:
    return {"day": 20261229, "regime": "ok", "code": code, "name": code, "kind": kind, "level": level, "adr": 0.05, "base_len": base_len,
            "next_earnings": "2027-02-20", "track": False, "prev_high": 99.5, "ref_close": 98.0, "vol20": 1_000_000, **kw}


def quote(code="US.A", last=101.5, prev=98.0, low=98.5, high=102.0, vol=300_000, now=NOW, lag=2, **kw) -> dict:
    return {"code": code, "last_price": last, "prev_close_price": prev, "low_price": low, "high_price": high, "volume": vol, "suspension": False,
            "data_date": f"{now.date()}", "data_time": (now.timestamp() - lag) * 1000, **kw}


class Client:
    def __init__(self, *quotes, now=NOW, lag=2):
        self.q = [quote("US.QQQ", 680, 675, now=now, lag=lag), quote("US.SPY", 738, 736, now=now, lag=lag), *quotes]
        self.calls, self.bars = [], []

    def post(self, path, obj):
        self.calls.append((path, obj))
        return {"data": {"quote_list": self.q}}


    def cur_kline(self, code, num, ktype, autype):
        self.calls.append(("cur-kline", code))
        if self.bars is None:
            raise OSError("限频")
        return self.bars


def bars(*vol, first="09:35"):
    t0 = int(et_datetime(DAY, first).timestamp() * 1000)
    return [{"time_key": f"{t0 + i * 300_000}", "volume": v} for i, v in enumerate(vol)]


def one(r, q, alerted=()):
    return qa.check([r], {q["code"]: q}, list(alerted), f"{DAY}")


class CheckTest(unittest.TestCase):
    def test_all_conditions(self):
        x, = one(row(), quote())["alerts"]
        self.assertAlmostEqual(x["chg"], 101.5 / 98 - 1)
        self.assertAlmostEqual(x["stop_width"], 1 - 98.5 / 101.5)
        self.assertIsNone(x["rvol"])                             # 报价里的成交量口径不对，量比另外用 5 分钟线算

    def test_narrow(self):
        r, q = row(level=110, narrow=100.0), quote()
        res = one(r, q)
        (x,) = res["narrow"]
        self.assertEqual((res["alerts"], res["partial"], x["level"], x["main"]), ([], [], 100.0, 110))
        self.assertAlmostEqual(x["over"], 0.015)
        self.assertEqual(one(r, quote(last=100.2))["narrow_partial"][0]["miss"], ["才涨 2.2%"])
        self.assertEqual(len(one({**r, "level": 101.8}, q)["faded"]), 1)             # 冲过原突破位又跌回，不算窄区突破
        self.assertEqual(len(one({**r, "level": 101}, q)["alerts"]), 1)              # 已经过了原突破位，按原来的提醒
        a = {"code": "US.A", "kind": "narrow", "time": "09:51", "price": 101, "low": 98.5}
        self.assertEqual(one(r, q, [a])["before"][0]["level"], 100.0)
        self.assertEqual(len(one({**r, "level": 101}, q, [a])["alerts"]), 1)         # 窄区报过，过原突破位再报一次

    def test_partial_says_which_condition_failed(self):
        for q, r, why in ((quote(last=106, high=106), row(), "已涨 8.2%，太远不追"), (quote(last=100.2), row(), "才涨 2.2%"),
                          (quote(vol=90_000), row(), "量才 9.0 万股"), (quote(), row(adr=0.02), "ADR 太低"),
                          (quote(last=101.5), row(level=100, prev_high=101.8), "没过昨天高点")):
            res = one(r, q)
            self.assertEqual((res["alerts"], res["partial"][0]["miss"]), ([], [why]))

    def test_below_level(self):
        self.assertEqual(one(row(), quote(last=99.9, high=100.0)), {"alerts": [], "narrow": [], "partial": [], "narrow_partial": [], "faded": [], "before": [], "missing": []})
        self.assertEqual(len(one(row(), quote(last=99.9, high=100.4))["faded"]), 1)

    def test_old_or_suspended_quote_is_missing(self):
        for q in (quote(data_date="2026-12-29"), quote(suspension=True), quote(last=0)):
            self.assertEqual(one(row(), q)["missing"], ["US.A"])
        self.assertEqual(qa.check([row()], {}, [], f"{DAY}")["missing"], ["US.A"])

    def test_split_overnight(self):
        """隔夜 1 拆 2：突破位、昨天高点跟着减半，均量翻倍。"""
        x, = one(row(), quote(last=50.75, prev=49.0, low=49.25, high=51, vol=600_000))["alerts"]
        self.assertAlmostEqual(x["level"], 50.0)
        self.assertAlmostEqual(x["vol20"], 2_000_000)
        x, = one(row(level=110, narrow=100.0), quote(last=50.75, prev=49.0, low=49.25, high=51, vol=600_000))["narrow"]
        self.assertAlmostEqual(x["level"], 50.0)

    def test_order(self):
        rows = [row("US.T", "track", base_len=None, track=True, why="未成形"), row("US.S", "building", base_len=5), row("US.L", "building", base_len=30), row("US.R")]
        res = qa.check(rows, {r["code"]: quote(r["code"]) for r in rows}, [], f"{DAY}")
        self.assertEqual([x["code"] for x in res["alerts"]], ["US.R", "US.L", "US.S", "US.T"])


class MessageTest(unittest.TestCase):
    def make(self, rows, quotes, alerted=(), rvol=0.8):
        res = qa.check(rows, {q["code"]: q for q in quotes}, list(alerted), f"{DAY}")
        for k in ("alerts", "narrow", "before", "partial"):
            for x in res[k]:
                x["rvol"] = rvol
        return qa.message(res, rows, {"US.QQQ": 0.004}, NOW), qa.table(res, DAY)

    def test_alert_row(self):
        note, (t,) = self.make([row("US.S", "building", base_len=5, track=True, next_earnings=None)], [quote("US.S", low=95)])
        for part in ("1 只升破突破位", "盯 1 只", "QQQ +0.4%", "支持做多"):
            self.assertIn(part, note)
        self.assertEqual(t["groups"], [{"name": "🚨 升破突破位（1）", "rows": [["S★", "101.50", ("+3.6%", "up"), "100.00", ("+1.5%", ""), ("0.8", "dim"), ("6.4%", "warn"),
                                                                          ("平台太短（5 天），财报日未知，没放量，止损太宽，不做", "")]]}])
        self.assertEqual(len(t["columns"]), 8)

    def test_groups_and_notes(self):
        rows = [row("US.A", next_earnings="2027-01-02", regime="mixed"), row("US.B"), row("US.C"), row("US.D")]
        note, (t,) = self.make(rows, [quote(), quote("US.B", last=100.2), quote("US.C", last=99, high=100.5), quote("US.D")],
                               [{"code": "US.D", "price": 101, "low": 98.5, "time": "09:51"}])
        self.assertIn("先只观察", note)
        self.assertEqual([(g["name"], g["rows"][0][0], g["rows"][0][-1]) for g in t["groups"]],
                         [("🚨 升破突破位（1）", "A", ("平台 15 天，财报约 3 天后，没放量", "")), ("今天提醒过的", "D", ("09:51 在 101.00 提醒，还在突破位上方", "up")),
                          ("升破了，但条件不全", "B", ("才涨 2.2%", "dim")), ("盘中冲过，又跌回", "C", ("最高到 100.50", "dim"))])

    def test_narrow_group(self):
        note, (t,) = self.make([row(level=110, narrow=100.0), row("US.B", level=110, narrow=100.0), row("US.C", level=110, narrow=100.0)],
                               [quote(), quote("US.B", last=100.2), quote("US.C")], [{"code": "US.C", "kind": "narrow", "price": 101, "low": 98.5, "time": "09:51"}], rvol=2.2)
        self.assertIn("名单里 1 只升破窄区突破位", note)
        self.assertEqual([g["name"] for g in t["groups"]], ["🔹 升破窄区突破位，还没到原突破位（1）", "今天提醒过的", "升破了窄区，但条件不全"])
        self.assertEqual((t["groups"][0]["rows"][0][3], t["groups"][0]["rows"][0][5], t["groups"][0]["rows"][0][-1]), ("100.00", ("2.2", "up"), ("原突破位 110.00，平台 15 天", "")))
        self.assertEqual(t["groups"][1]["rows"][0][-1], ("09:51 在 101.00 提醒，还在窄区上方", "up"))
        self.assertEqual(t["groups"][2]["rows"], ["B（才涨 2.2%）"])

    def test_nothing_triggered_still_says_so(self):
        note, tables = self.make([row()], [quote(last=99, high=99.5)])
        self.assertIn("没有触发的", note)
        self.assertEqual(tables, [])


def lead(code="US.L", level=100.0, theme="软件", why="回调太深", rank=1.0, **kw) -> dict:
    return {"day": 20261229, "code": code, "adr": 0.05, "prev_high": 99.5, "ref_close": 98.0, "level": level, "vol20": 1_000_000,
            "rank": rank, "theme": theme, "why": why, **kw}


class RatioTest(unittest.TestCase):
    def test_bar_ratio(self):
        ks = bars(40_000, 30_000, 25_000, 25_000, 99_000)                             # 最后一根 09:55 还没走完
        self.assertAlmostEqual(qa.bar_ratio(ks, 1_000_000, NOW), 120_000 / (1_000_000 * qa.qs.day_share(20)))
        self.assertIsNone(qa.bar_ratio(bars(1, 2), 1_000_000, et_datetime(DAY, "10:36")))      # 线太旧
        self.assertIsNone(qa.bar_ratio([], 1_000_000, NOW))
        old = [{**k, "time_key": f"{int(k['time_key']) - 86_400_000}"} for k in ks]
        self.assertAlmostEqual(qa.bar_ratio(old + ks, 1_000_000, NOW), qa.bar_ratio(ks, 1_000_000, NOW))   # 昨天的不算

    def test_capped_and_new_ones_first(self):
        c, res = Client(), {k: [{"code": f"US.{k}{i}", "vol20": 1e6, "rvol": None} for i in range(6)] for k in ("partial", "before", "alerts", "narrow")}
        qa.add_ratio(c, res, NOW, sleep=lambda s: None)
        self.assertEqual([x for _, x in c.calls], [f"US.alerts{i}" for i in range(6)] + [f"US.narrow{i}" for i in range(4)])
        half = et_datetime(dt.date(2026, 12, 24), "10:36")
        c.calls.clear()
        qa.add_ratio(c, res, half, sleep=lambda s: None)
        self.assertEqual(c.calls, [])                                                 # 半日市没有对照


class MarketTest(unittest.TestCase):
    def go(self, leaders, quotes, alerted=(), listed=()):
        return qa.market(leaders, {q["code"]: q for q in quotes}, list(alerted), f"{DAY}", set(listed))

    def test_hits_need_scan_conditions_and_new_high_and_not_listed(self):
        rows = [lead("US.OK", rank=2), lead("US.LOW", level=103), lead("US.FAR"), lead("US.THIN"), lead("US.IN", why=""), lead("US.OLD"), lead("US.TOP", theme="广播", rank=0.5)]
        qs_ = [quote("US.OK"), quote("US.LOW"), quote("US.FAR", last=106), quote("US.THIN", vol=9e4), quote("US.IN"), quote("US.OLD", data_date="2026-12-29"), quote("US.TOP")]
        m = self.go(rows, qs_, listed=["US.IN"])
        self.assertEqual([x["code"] for x in m["hits"]], ["US.TOP", "US.OK"])
        self.assertEqual(m["crowd"], [("软件", ["OK", "LOW", "IN"])])            # 扎堆不看新高，也算名单里的
        self.assertEqual((m["n"], m["missing"]), (7, 1))

    def test_seen_ones_go_last_and_say_when(self):
        rows = [lead("US.A", rank=0.1), lead("US.B", rank=3, theme="网络安全概念")]
        m = self.go(rows, [quote("US.A"), quote("US.B")], [{"code": "US.A", "kind": "market", "time": "09:51"}, {"code": "US.A", "kind": "market", "time": "10:36"}])
        t, = qa.market_table(m)
        self.assertEqual([(r[0], r[-2][0], r[-1]) for r in t["groups"][0]["rows"]], [("B", "网络安全", ("回调太深", "")), ("A", "软件", ("09:51 报过，回调太深", "dim"))])
        self.assertTrue(all(len(r) == len(t["columns"]) for r in t["groups"][0]["rows"]))

    def test_too_many_rows_are_named_not_dropped(self):
        n = qa.MARKET_ROWS + 3
        rows = [lead(f"US.X{i}", rank=i, theme="") for i in range(n)]
        g, = qa.market_table(self.go(rows, [quote(r["code"]) for r in rows]))[0]["groups"]
        self.assertEqual((g["name"], len(g["rows"]), g["rows"][-1]), (f"创近 42 天新高（{n}）", qa.MARKET_ROWS + 1, f"另外：X{n - 3}、X{n - 2}、X{n - 1}"))

    def test_nothing(self):
        self.assertEqual(qa.market_table(self.go([lead()], [quote("US.L", last=99)])), [])


class RunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sent = []
        qh.save(os.path.join(self.dir.name, qa.NEXT), [row()])

    def go(self, client, now=NOW, ok=True):
        return qa.run(client, self.dir.name, now, lambda note, tables: self.sent.append("\n".join([note, *map(qt.as_text, tables)])) or ok)

    def log(self):
        return qh.load(os.path.join(self.dir.name, qa.ALERTS))

    def test_alert_once_then_follow(self):
        c = Client(quote())
        self.assertEqual(self.go(c)[0], 0)
        self.assertEqual(c.calls[0][1]["code_list"], ["US.QQQ", "US.SPY", "US.A"])
        self.assertEqual([(a["day"], a["code"], a["time"]) for a in self.log()], [(20261230, "US.A", "09:51")])
        later = et_datetime(DAY, "10:36")
        for q, want in ((quote(now=later), "还在突破位上方"), (quote(last=99, now=later), "跌回突破位下方"), (quote(last=99, low=98, now=later), "跌破提醒时的当日低点")):
            self.assertEqual(self.go(Client(q, now=later), later)[0], 0)
            self.assertIn(want, self.sent[-1])
            self.assertIn("没有新触发的", self.sent[-1])
        self.assertEqual(len(self.log()), 1)

    def test_market_table_recorded_once(self):
        qh.save(os.path.join(self.dir.name, qa.LEADERS), [lead(), lead("US.A", why="")])
        for now, new in ((NOW, "新出现 1 只"), (et_datetime(DAY, "10:36"), "新出现 0 只")):
            c = Client(quote(now=now), quote("US.L", now=now), now=now)
            self.assertEqual(self.go(c, now)[0], 0)
            self.assertEqual(c.calls[0][1]["code_list"], ["US.QQQ", "US.SPY", "US.A", "US.L"])       # 重复的只取一次
            self.assertIn("全市场：1 只领涨股创新高，其中" + new, self.sent[-1])
        self.assertEqual([(a["code"], a["kind"]) for a in self.log()], [("US.A", "ready"), ("US.L", "market")])

    def test_narrow_is_recorded_as_its_own_kind_with_volume(self):
        qh.save(os.path.join(self.dir.name, qa.NEXT), [row(level=110, narrow=100.0)])
        c = Client(quote(vol=900_000))
        c.bars = bars(40_000, 30_000, 25_000, 25_000)                                  # 到 09:50 共 12 万股，平时约成交日均的 6.3%
        self.assertEqual(self.go(c)[0], 0)
        (a,) = self.log()
        self.assertEqual((a["kind"], a["level"]), ("narrow", 100.0))
        self.assertAlmostEqual(a["rvol"], 1.9, 1)                                      # 报价里的 90 万股不能用
        self.assertEqual(self.go(Client(quote(now=et_datetime(DAY, "10:36")), now=et_datetime(DAY, "10:36")), et_datetime(DAY, "10:36"))[0], 0)
        (v1, v2) = qh.load(os.path.join(self.dir.name, qa.VOLUME))                     # 攒校准数据
        self.assertEqual((v1["time"], v1["vol"]["US.A"], v2["time"]), ("09:51", 900_000, "10:36"))
        qa.close_volume(Client(quote(vol=5_000_000)), self.dir.name, 20261230)
        qa.close_volume(Client(quote(vol=5_000_000)), self.dir.name, 20261231)         # 那天盘中没记过，不补
        self.assertEqual([(r["day"], r["time"], r["vol"]["US.A"]) for r in qh.load(os.path.join(self.dir.name, qa.VOLUME))][2:], [(20261230, "close", 5_000_000)])

    def test_bars_unavailable_still_pushes(self):
        c = Client(quote())
        c.bars = None
        with self.assertLogs("qulla", "WARNING"):
            self.assertEqual(self.go(c)[0], 0)
        self.assertIsNone(self.log()[0]["rvol"])
        self.assertIn("量比 —", self.sent[0])

    def test_volume_log_is_trimmed(self):
        for d in range(1, 15):
            qa.save_volume(self.dir.name, 20261200 + d, "09:50", {})
        self.assertEqual(len(qh.load(os.path.join(self.dir.name, qa.VOLUME))), qa.VOLUME_DAYS)

    def test_old_leader_file_is_not_used(self):
        qh.save(os.path.join(self.dir.name, qa.LEADERS), [lead(day=20261228)])
        self.assertEqual(self.go(Client(quote(), quote("US.L")))[0], 0)
        self.assertIn("没有昨晚的领涨股数据，这次没扫", self.sent[0])
        self.assertNotIn("全市场扫描", self.sent[0])

    def test_fetch_in_batches(self):
        c = Client()
        qa.fetch(c, [f"US.{i}" for i in range(900)])
        self.assertEqual([len(o["code_list"]) for _, o in c.calls], [400, 400, 100])

    def test_yesterdays_alert_does_not_block_today(self):
        qh.save(os.path.join(self.dir.name, qa.ALERTS), [{"day": 20261229, "code": "US.A", "price": 1, "low": 1}])
        self.go(Client(quote()))
        self.assertIn("1 只升破突破位", self.sent[0])
        self.assertEqual(len(self.log()), 2)

    def test_refuses(self):
        """不该推的情况一条都不发、也不记录。"""
        for now, code in ((et_datetime(DAY, "09:34"), 2), (et_datetime(DAY, "16:00"), 2), (et_datetime(dt.date(2027, 1, 1), "10:00"), 2),
                          (et_datetime(dt.date(2026, 12, 31), "09:51"), 2)):       # 最后一个：名单还是前天的
            self.assertEqual(self.go(Client(quote(now=now), now=now), now)[0], code)
        self.assertEqual(self.go(Client(quote(), lag=900))[0], 3)
        self.assertIn("延时 15 分钟", self.go(Client(quote(), lag=900))[1])
        self.assertEqual(self.go(Client(quote(), now=et_datetime(dt.date(2026, 12, 29), "15:59")))[0], 3)
        self.assertEqual((self.sent, self.log()), ([], []))
        self.assertEqual(qa.run(Client(quote()), tempfile.gettempdir() + "/no-such-dir", NOW)[0], 2)

    def test_failed_push_is_not_recorded(self):
        self.assertEqual(self.go(Client(quote()), ok=False)[0], 4)
        self.assertEqual(self.log(), [])

    def test_print_only(self):
        code, text = qa.run(Client(quote()), self.dir.name, NOW)
        self.assertEqual((code, self.log()), (0, []))
        self.assertIn("1 只升破突破位", text)


class NextRowsTest(unittest.TestCase):
    def test_leader_rows(self):
        bars = [Bar(i, 100, 101, 99, 100, 1000) for i in range(60)]
        bars[10] = Bar(10, 100, 500, 99, 100, 1000)                 # 42 天以前的高点不算
        bars[30] = Bar(30, 100, 120, 99, 100, 1000)
        x = lambda c, rank: {"code": c, "name": c, "bars": bars, "rank": rank, "theme": "软件", "why": "回调太深"}   # noqa: E731
        out = qa.leader_rows({"data_day": 20261229, "leaders": [x("US.B", 3.0), x("US.A", 0.1234)]})
        self.assertEqual([(r["code"], r["rank"], r["level"], r["prev_high"], r["ref_close"], r["vol20"]) for r in out],
                         [("US.A", 0.12, 120, 101, 100, 1000), ("US.B", 3.0, 120, 101, 100, 1000)])

    def test_rows(self):
        bars = [Bar(20261200 + i, 100, 101, 99, 100, 1000) for i in range(1, 30)]
        m = {"pivot": 101.0, "adr": 0.05, "base_len": 12}
        pick = lambda code, setup, status: {"code": code, "name": code, "hit": Hit(setup, status, 50, 20261229, m, []), "bars": bars, "next_earnings": None}   # noqa: E731
        w = lambda code, state, metrics={"high": 105.0, "adr": 0.03}: {"code": code, "name": code, "state": state, "metrics": metrics, "bars": bars}   # noqa: E731
        res = {"data_day": 20261229, "picks": [pick("US.R", "breakout", "ready"), pick("US.B", "breakout", "building"), pick("US.T", "breakout", "triggered"), pick("US.E", "ep", "new")],
               "watch": [w("US.B", "突破·构筑中"), w("US.W", "未成形：没有更高的低点"), w("US.X", "正在被收购，不看形态"), w("US.N", "没有当天日线，没检测", None)]}
        rows = {r["code"]: r for r in qa.next_rows(res, "ok")}
        self.assertEqual({c: (r["kind"], r["level"], r["track"]) for c, r in rows.items()},
                         {"US.R": ("ready", 101.0, False), "US.B": ("building", 101.0, True), "US.W": ("track", 105.0, True)})
        self.assertEqual((rows["US.R"]["prev_high"], rows["US.R"]["ref_close"], rows["US.R"]["vol20"]), (101, 100, 1000))


if __name__ == "__main__":
    unittest.main()
