"""影子组 W（12/21 用户定，rules_registry: shadow_no_mig_aligned）：与 B 同规则，墙体迁移同向不开仓。"""
import datetime as dt
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import baseline as B  # noqa: E402
from config import SystemConfig, et_datetime  # noqa: E402
from detector import SignalDetector  # noqa: E402
from tests.test_baseline import CLIFF_CELLS, DAY, REJECT_PATH, payload  # noqa: E402


def sig(direction, migration):
    return types.SimpleNamespace(cand=types.SimpleNamespace(direction=direction), migration=migration)


class MigrationAlignedTest(unittest.TestCase):
    def test_aligned(self):
        self.assertTrue(B.migration_aligned(sig("BULLISH", "MIGRATING_UP")))
        self.assertTrue(B.migration_aligned(sig("BEARISH", "MIGRATING_DOWN")))
        for d, m in (("BULLISH", "MIGRATING_DOWN"), ("BEARISH", "MIGRATING_UP"), ("BULLISH", "STABLE"),
                     ("BEARISH", "WHIPSAW"), ("BULLISH", "STABLE")):
            self.assertFalse(B.migration_aligned(sig(d, m)), (d, m))


class EngineSkipTest(unittest.TestCase):
    def run_day(self, skip: bool, migration: str):
        cfg = SystemConfig.load(None)
        cfg.bl_skip_migration_aligned = skip
        eng = B.BaselineEngine(cfg, None, SignalDetector(cfg, []), B.BaselineTrader(cfg))
        t0 = et_datetime(DAY, "10:00")
        with mock.patch.object(B, "wall_migration", lambda frames, gmin: migration):
            for i, s in enumerate(REJECT_PATH):
                t = t0 + dt.timedelta(minutes=5 * i)
                eng.on_snapshot("TEST", payload(s, CLIFF_CELLS, t=t), t + dt.timedelta(minutes=5), frame_t=t)
        return eng

    def test_w_skips_aligned_only(self):
        self.assertTrue(self.run_day(False, "MIGRATING_DOWN").pending)    # B：悬崖（看跌）+ 墙体下移照常出信号
        self.assertFalse(self.run_day(True, "MIGRATING_DOWN").pending)    # W：同向 → 不开仓
        self.assertTrue(self.run_day(True, "STABLE").pending)             # W：墙体稳定照常开

    def test_default_off_for_b(self):
        cfg = SystemConfig.load(None)
        self.assertFalse(cfg.bl_skip_migration_aligned)
        self.assertTrue(cfg.live_shadow_no_mig_aligned)


if __name__ == "__main__":
    unittest.main()
