"""用户 12/22 定：程序故障造成的单不计入样本外统计，但逐笔列出。"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import oos_report as O  # noqa: E402
from rules_registry import EXCLUDED_TRADES  # noqa: E402


class ExcludedTradesTest(unittest.TestCase):
    def test_live_only(self):
        ids = lambda f: [r["position_id"] for r in O._trades(f)]
        self.assertEqual(ids("live/trades_2026-12-21.csv"), [f"P20261221-000{i}" for i in (1, 2, 4, 3)])
        self.assertEqual(len(ids("live/trades_2026-12-21_S.csv")), 4)
        self.assertEqual(len(O.load("live/trades_2026-12-21.csv")), 6)       # 回放路径（不传 exclude）不受影响
        self.assertEqual(len(O.load("live/trades_2026-12-21.csv", EXCLUDED_TRADES)), 4)
        self.assertEqual(sum("| P2026" in x or "| S2026" in x for x in O.excluded_section()), 4)

    def test_shadow_w_section(self):
        self.assertIn("还没有影子组 W 交易日", "".join(O.shadow_w_section("/nonexistent")))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(O, "SHADOW_W_START", dt.date(2026, 12, 18)):
            head = "position_id,ticker,action,entry_time,realized_roi_pct,realized_pnl,bl_migration\n"
            a = "P1,TSLA,BUY_PUT,2026-12-18T11:46-05:00,-6.3,-42,MIGRATING_DOWN\n"      # 同向：W 不开
            b = "P2,AMD,BUY_CALL,2026-12-18T12:00-05:00,10,60,MIGRATING_DOWN\n"        # 反向：照开
            open(os.path.join(d, "trades_2026-12-18.csv"), "w").write(head + a + b)
            open(os.path.join(d, "trades_2026-12-18_W.csv"), "w").write(head + b.replace("P2", "W1"))
            open(os.path.join(d, "trades_2026-12-18_S.csv"), "w").write(head + a)
            t = "\n".join(O.shadow_w_section(d))
        self.assertIn("| B 全部（实际 $+18） | 1 | 2 |", t)
        self.assertIn("| W 全部（实际 $+60） | 1 | 1 |", t)
        self.assertIn("W 没开的：12-18 11:46 TSLA（B -6%，-42）", t)


if __name__ == "__main__":
    unittest.main()
