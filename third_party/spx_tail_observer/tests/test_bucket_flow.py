"""[本地修改 2026-12-01] 每分钟汇总成交模式（NIGHTWATCH_FLOW_SOURCE=bucket）的测试。原版测试不变。"""
import asyncio
from datetime import datetime
import unittest

from observer.clock import NY
from observer.config import Config
from observer.nightwatch import BUCKET_GIVE_UP, NightwatchEngine, Result, Service

DAY = "2026-11-17"
NOW = datetime(2026, 11, 17, 15, 40, 45, tzinfo=NY).timestamp()   # 15:40:45 ET


def iso(ts):
    return datetime.fromtimestamp(ts, NY).isoformat()


def engine(started=NOW-1200):
    e = NightwatchEngine(Config(source="nightwatch", nightwatch_key="fake-test-only", nightwatch_flow_source="bucket"))
    e.started_at = started
    e.roll_day(NOW)
    e.apply_gex({"ticker": "SPX", "session_date_et": DAY, "snapshot_at": iso(NOW), "spot_usd": 7400, "state": "fresh",
                 "strikes": [{"strike_usd": 7405, "net_gex_usd": 123}], "summary": {"total_gex_usd": 123}},
                {"data_freshness_seconds": 0}, NOW)
    return e


SUMMARY = {"present": True, "call_premium_usd": 100000, "call_ask_premium_usd": 50000, "call_bid_premium_usd": 40000,
           "put_premium_usd": 100000, "put_ask_premium_usd": 45000, "put_bid_premium_usd": 45000}


def row(sym="O:SPXW261117C07405000", n=100, gross=20000, net=6000):
    return {"contract_symbol": sym, "flow_contracts": n, "gross_premium_usd": gross, "net_premium_usd": net}


class BucketEngineTests(unittest.TestCase):
    def test_split_and_minute_placement(self):
        e = engine()
        start = NOW - 105   # 15:39:00
        start = start - start % 60
        e.apply_flow_bucket(start, SUMMARY, [row()], NOW)
        d = e.daily[(7405., "C")]
        self.assertAlmostEqual(d["volume"], 100)
        # 已知占比 0.9：买 = (0.9×20000 + 6000)/2 = 12000 → 60 张；卖 6000 → 30 张；未知 10 张
        self.assertAlmostEqual(d["buy"], 60)
        self.assertAlmostEqual(d["sell"], 30)
        self.assertAlmostEqual(d["unknown"], 10)
        trades = list(e.option((7405., "C")).trades)
        self.assertTrue(all(start <= t["flow_at"] < start+60 and start <= t["ts"] < start+60 for t in trades))
        self.assertEqual(len({t["aggregate_id"] for t in trades}), 3)

    def test_other_expiry_and_bad_rows_ignored(self):
        e = engine()
        e.apply_flow_bucket(NOW-120, SUMMARY, [row(sym="O:SPXW261118C07405000"), row(n=0), {"contract_symbol": None}], NOW)
        self.assertFalse(e.daily)

    def test_big_print_signals_without_volume(self):
        e = engine()
        e.spot, e.spot_at = 7400, NOW
        big = {"aggregate_id": "b1", "kind": "order", "contract_symbol": "O:SPXW261117C07405000", "occurred_at": iso(NOW-5),
               "contracts": 60, "premium_usd": 12000, "nbbo_bid_usd": 1.9, "nbbo_ask_usd": 2.0}
        q = e.option((7405., "C"))
        q.bid, q.ask, q.bid_at, q.ask_at = 1.9, 2.0, NOW, NOW
        e.apply_big_print(big, NOW)
        e.apply_big_print(big, NOW+1)   # 同一 aggregate 只处理一次
        self.assertEqual(len(e.signals), 1)
        self.assertFalse(e.daily)       # 大单不计入成交量（避免与汇总重复）


class FakeClient:
    def __init__(self, available):
        self.available = available   # {bucket_start: [rows]}
        self.calls = []

    async def get(self, path, params=None, command=None):
        self.calls.append((path, dict(params or {})))
        if path.endswith("/bucket"):
            start = params["bucket_start_micros"] / 1e6
            if params["section"] == "summary":
                present = start in self.available
                return Result(200, {"zero_dte": dict(SUMMARY, present=present) if present else {"present": False}}, {}, {})
            return Result(200, {"rows": self.available.get(start, []), "next_cursor": None}, {}, {})
        return Result(200, [], {}, {})


class BucketServiceTests(unittest.TestCase):
    def run_flow(self, e, client, now):
        s = Service(e.cfg, e, client)
        s.day = e.day
        asyncio.run(s.flow_buckets(now))
        return s

    def test_backfill_coverage_and_readiness(self):
        e = engine(started=NOW-60)
        m = NOW - NOW % 60                     # 15:40:00
        avail = {m-60*i: [row()] for i in range(1, 12)}
        c = FakeClient(avail)
        s = self.run_flow(e, c, NOW)
        # 15:40:45：15:39 那一分钟结束才 45 秒 → 已到 BUCKET_READY_DELAY，拉到；15:40 本分钟不拉
        self.assertEqual(s.bucket_last, m-60)
        self.assertEqual(s.bucket_next, m)
        self.assertFalse(e.flow_gap)
        self.assertIsNotNone(e.flow_covered_at)
        self.assertGreaterEqual(e.daily[(7405., "C")]["volume"], 1000)   # 回补 10 分钟
        self.assertFalse(any(p.get("bucket_start_micros") == int(m*1e6) for _, p in c.calls))
        big = [p for path, p in c.calls if path.endswith("/flow/trades")]
        self.assertEqual(len(big), 2)   # ≥$5 万 和 ≥50 张各一页
        self.assertIn("min_contracts", big[1])

    def test_missing_minute_waits_then_gives_up(self):
        e = engine(started=NOW-60)
        m = NOW - NOW % 60
        c = FakeClient({})
        s = self.run_flow(e, c, NOW)
        self.assertTrue(e.flow_gap)        # 一分钟都没拿到 → 缺口，原规则待命
        first = s.bucket_next
        asyncio.run(s.flow_buckets(first + 60 + BUCKET_GIVE_UP + 5))
        self.assertGreater(s.bucket_missing, 0)


if __name__ == "__main__":
    unittest.main()
