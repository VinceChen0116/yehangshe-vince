"""候选淘汰记录（candidate_log.py / BaselineEngine.cand_log / candidates_replay.gate）：只记录，不改变开仓结果。"""
import datetime as dt
import gzip
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402
from candidate_log import CandidateLog, reason_key, summarize  # noqa: E402
from candidates_replay import gate  # noqa: E402
from config import SystemConfig, et_datetime  # noqa: E402
from detector import SignalDetector  # noqa: E402
from tests.test_baseline import CLIFF_CELLS, DAY, REJECT_PATH, payload  # noqa: E402


def read(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


class EngineCandidateLogTest(unittest.TestCase):
    def run_day(self, with_log: bool):
        cfg = SystemConfig.load(None)
        tr = B.BaselineTrader(cfg)
        eng = B.BaselineEngine(cfg, None, SignalDetector(cfg, []), tr)
        d = tempfile.mkdtemp()
        clog = CandidateLog(DAY, data_dir=d, out_dir=d) if with_log else None
        eng.cand_log = clog
        t0 = et_datetime(DAY, "10:00")
        for i, s in enumerate(REJECT_PATH):
            t = t0 + dt.timedelta(minutes=5 * i)
            eng.on_snapshot("TEST", payload(s, CLIFF_CELLS, t=t), t + dt.timedelta(minutes=5), frame_t=t)
        t15 = et_datetime(DAY, "15:00")
        eng.on_snapshot("TEST", payload(100.4, CLIFF_CELLS, t=t15), t15 + dt.timedelta(minutes=5), frame_t=t15)
        return eng, (clog.finish() if clog else None)

    def test_records_and_same_result(self):
        eng_log, out = self.run_day(True)
        eng_plain, _ = self.run_day(False)
        self.assertEqual(sorted(eng_log.pending), sorted(eng_plain.pending))   # 记录不改变信号
        rows = read(out)
        kinds = [r["outcome"] for r in rows]
        self.assertIn("no_signal", kinds)                                      # 开盘前几根：没有 15 分钟涨跌
        self.assertIn("signal", kinds)
        self.assertEqual(rows[-1]["outcome"], "blocked")                       # 15:00 后被门槛挡下
        ns = next(r for r in rows if r["outcome"] == "no_signal")
        self.assertTrue(any(x.startswith("悬崖：") for x in ns["reasons"]), ns)
        self.assertEqual(ns["frame"], "10:00")
        self.assertEqual(ns["at"], "10:05:00")
        self.assertIn("【悬崖】没通过的原因", summarize(out))


class ReasonKeyTest(unittest.TestCase):
    def test_numbers_stripped(self):
        self.assertEqual(reason_key("离天花板 1.95% > 1.80%"), reason_key("离天花板 2.10% > 1.80%"))
        self.assertEqual(reason_key("几何与触发通过但评分 48 < 55（CLIFF 评分 48 | ...）"), "几何与触发通过但评分 # < #")


class ReplayGateTest(unittest.TestCase):
    def test_gate(self):
        cfg = SystemConfig.load(None)
        t = lambda hm: et_datetime(DAY, hm)  # noqa: E731
        trades = [{"ticker": "NVDA", "entry": t("09:51") + dt.timedelta(seconds=59), "exit": t("10:04")},
                  {"ticker": "GOOGL", "entry": t("10:00"), "exit": t("10:10")}]
        self.assertEqual(gate(trades, "NVDA", t("09:51") + dt.timedelta(seconds=25), cfg), "")   # 开仓那一轮本身不挡
        self.assertEqual(gate(trades, "NVDA", t("10:00"), cfg), "该标的已有持仓")
        self.assertEqual(gate(trades, "NVDA", t("10:20"), cfg), "平仓冷却期中")
        self.assertEqual(gate(trades, "NVDA", t("10:35"), cfg), "")
        self.assertEqual(gate(trades, "GOOG", t("10:30"), cfg), "平仓冷却期中")   # 同底层共享冷却
        self.assertEqual(gate(trades, "AAPL", t("15:01"), cfg), "15:00 后不开日内单（baseline 尾盘为隔夜模式）")

    def test_gate_cutoff_13_by_date(self):
        """12/21 起 13:00 后不开新仓；复刻历史实盘时，生效日之前仍按当时的 15:00。"""
        cfg = SystemConfig.load(None)
        before = dt.date(2026, 12, 18)
        after = dt.date(2026, 12, 21)
        self.assertEqual(gate([], "AAPL", et_datetime(before, "13:30"), cfg), "")
        self.assertEqual(gate([], "AAPL", et_datetime(after, "12:59"), cfg), "")
        self.assertEqual(gate([], "AAPL", et_datetime(after, "13:00"), cfg), "13:00 后不开新仓")


class EngineCutoffTest(unittest.TestCase):
    def test_can_enter_13(self):
        import baseline
        cfg = SystemConfig.load(None)
        eng = baseline.BaselineEngine.__new__(baseline.BaselineEngine)
        eng.cfg = cfg

        class T:
            def open_for(self, t): return None
            def trades_today(self, t, d): return []
        eng.trader = T()
        eng.last_exit_for = lambda t: None
        d = dt.date(2026, 12, 21)
        self.assertEqual(eng.can_enter("AAPL", et_datetime(d, "12:59")), (True, ""))
        self.assertEqual(eng.can_enter("AAPL", et_datetime(d, "13:00")), (False, "13:00 后不开新仓"))
        self.assertEqual(eng.can_enter("AAPL", et_datetime(d, "15:05"))[0], False)
        cfg2 = SystemConfig.load(None); cfg2.bl_entry_cutoff = ""      # 关掉就回到 15:00
        eng.cfg = cfg2
        self.assertEqual(eng.can_enter("AAPL", et_datetime(d, "14:00")), (True, ""))


if __name__ == "__main__":
    unittest.main()
