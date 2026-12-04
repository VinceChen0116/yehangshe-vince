"""12/04 用户定：B 标的池固定 50 只，不按预算守卫压缩；配额 < quota_soft_floor 时才退回；按 张数 × 权利金 排名（0 配额）。"""
import datetime as dt
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import SystemConfig   # noqa: E402
import detector                   # noqa: E402
import main                       # noqa: E402


def entries(n):
    return [detector.UniverseEntry(ticker=f"T{i:03d}", rank=i, total_volume=1e6 - i, call_volume=5e5, put_volume=5e5,
                                   oi_current=1e6, oi_change_pct=0.0, vol_oi_ratio=0.1, pcr=1.0, bias="NEUTRAL",
                                   score=0.0, reasons=[]) for i in range(n)]


class FakeClient:
    def __init__(self, rem):
        self.quota_remaining = rem


class TestPoolSize(unittest.TestCase):
    def build(self, rem, n=77):
        cfg = SystemConfig.load(None)
        cfg.intraday_rules = "baseline"
        cfg.trades_csv = os.path.join(os.path.dirname(__file__), "_tmp_pool", "trades_2026-12-07.csv")
        cfg.live_persist_state = False
        with mock.patch.object(main, "UniverseFilter") as UF:
            UF.return_value.build.return_value = entries(n)
            universe, accts = main.build_live_accounts(cfg, FakeClient(rem), dt.date(2026, 12, 7), None)
        return universe, {a.name: len(a.tickers) for a in accts}

    def test_fixed_50_despite_low_budget(self):
        universe, sizes = self.build(54_000)          # 预算守卫只会给 ~29 只
        self.assertEqual(len(universe), 50)
        self.assertEqual(sizes["B"], 50)

    def test_falls_back_when_quota_nearly_gone(self):
        universe, sizes = self.build(4_000)
        self.assertLess(sizes["B"], 50)

    def test_fewer_candidates_than_65(self):
        universe, sizes = self.build(54_000, n=40)
        self.assertEqual(sizes["B"], 40)

    def test_rank_by_premium(self):
        """张数多但便宜的毛票，排到张数少但权利金大的大票后面；取不到权利金的按中位每张权利金估算。"""
        es = entries(4)
        names = ["RIOT", "AVGO", "AMD", "XXX"]
        for e, t in zip(es, names):
            e.ticker = t
        es[3].total_volume = 50_000                                         # XXX：5 万张，取不到权利金
        prem = {"RIOT": (260_000, 8e6), "AVGO": (200_000, 2.3e8), "AMD": (640_000, 3e8)}     # XXX 取不到

        class C:
            calls = []

            def get(self, path, params=None):
                t = path.split("/")[4]
                C.calls.append((t, params["session_date"]))
                if t not in prem:
                    raise RuntimeError("404")
                c, p = prem[t]
                return {"data": {"summary": {"flow_contracts": c, "gross_premium_usd": p}}}
        cfg = SystemConfig.load(None)
        out = detector.UniverseFilter(cfg).rank_by_premium(C(), es, dt.date(2026, 12, 7))
        self.assertEqual([e.ticker for e in out[:2]], ["AMD", "AVGO"])
        self.assertEqual([e.rank for e in out], [1, 2, 3, 4])
        self.assertEqual(out[1].vol_rank, 1)                               # AVGO 原张数排名
        self.assertEqual({d for _, d in C.calls}, {"2026-12-04"})        # 周一用上周五
        self.assertGreater(next(e for e in out if e.ticker == "XXX").premium_usd, 0)


if __name__ == "__main__":
    unittest.main()
