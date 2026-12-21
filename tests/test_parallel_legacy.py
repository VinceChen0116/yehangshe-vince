"""旧规则 L 账户与 baseline 并行（2026-11-16 用户定）：账户搭建、按金额开仓、交易明细文件名（0 配额）。
python3 -m unittest tests.test_parallel_legacy -v"""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main   # noqa: E402
from config import SystemConfig   # noqa: E402
from paper_trader import PaperTrader   # noqa: E402


def entry(t, strict=False):
    e = mock.Mock()
    e.ticker, e.rank = t, 1
    e._strict = strict
    return e


class ParallelLegacyTest(unittest.TestCase):
    _notifier = None

    def build(self, **over):
        cfg = SystemConfig.load(None)
        cfg.live_parallel_legacy = True          # 11/30 起默认关；这里测打开时的行为
        cfg.live_shadow_relaxed_lock = False     # 影子组另测
        cfg.live_shadow_no_mig_aligned = False   # 影子组 W 另测
        cfg.trades_csv = "live/trades_2026-11-16.csv"
        for k, v in over.items():
            setattr(cfg, k, v)
        uni = [entry("NVDA", True), entry("AMD")]
        with mock.patch.object(main, "UniverseFilter") as uf, \
                mock.patch.object(main, "is_strict", side_effect=lambda e, c: e._strict), \
                mock.patch.object(main, "budget_cap", return_value=60):
            uf.return_value.build.return_value = list(uni)
            client = mock.Mock(quota_remaining=99999)
            return main.build_live_accounts(cfg, client, dt.date(2026, 11, 16), self._notifier)[1]

    def test_accounts(self):
        acc = {a.name: a for a in self.build()}
        self.assertEqual(sorted(acc), ["A", "B", "L"])
        self.assertEqual(acc["B"].cfg.intraday_rules, "baseline")
        self.assertEqual(acc["L"].cfg.intraday_rules, "legacy")
        self.assertEqual(acc["L"].tickers, acc["B"].tickers)            # 同一份标的池
        self.assertTrue(acc["L"].cfg.legacy_notional_sizing)
        self.assertFalse(acc["B"].cfg.legacy_notional_sizing)
        self.assertEqual(acc["L"].cfg.trades_csv, "live/trades_2026-11-16_L.csv")
        self.assertEqual(acc["B"].cfg.trades_csv, "live/trades_2026-11-16.csv")
        self.assertEqual(type(acc["L"].trader), PaperTrader)

    def test_legacy_discord_off(self):
        """11/25 用户定：L 不推 Discord（默认关），B / A 照常推。"""
        from notify import DiscordNotifier
        self._notifier = DiscordNotifier("")
        try:
            acc = {a.name: a for a in self.build()}
            self.assertIsNone(acc["L"].trader.notifier)
            self.assertIsNotNone(acc["B"].trader.notifier)
            self.assertIsNotNone(acc["A"].trader.notifier)
            acc = {a.name: a for a in self.build(live_legacy_discord=True)}
            self.assertIsNotNone(acc["L"].trader.notifier)
        finally:
            self._notifier = None

    def test_default_off(self):              # 11/30 用户定：停掉旧规则 L，只跑 baseline
        self.assertFalse(SystemConfig().live_parallel_legacy)

    def test_shadow_account(self):           # 12/02 用户定：影子组 S，只换悬崖 / 跳板出场，不推 Discord
        from notify import DiscordNotifier
        import baseline as B
        self._notifier = DiscordNotifier("")
        try:
            acc = {a.name: a for a in self.build(live_parallel_legacy=False, live_shadow_relaxed_lock=True)}
        finally:
            self._notifier = None
        self.assertEqual(sorted(acc), ["A", "B", "S"])
        s, b = acc["S"], acc["B"]
        self.assertIsNone(s.trader.notifier)
        self.assertIsNotNone(b.trader.notifier)
        self.assertEqual(s.tickers, b.tickers)
        self.assertEqual(s.cfg.trades_csv, "live/trades_2026-11-16_S.csv")
        self.assertEqual(s.cfg.position_id_prefix, "S")
        self.assertEqual(b.cfg.position_id_prefix, "P")
        self.assertEqual(b.trader.ew_by_struct, {})
        self.assertIsNone(b.cfg.bl_exit_overrides_by_structure)
        self.assertEqual(sorted(s.trader.ew_by_struct), sorted(B.SHADOW_STRUCTURES))
        self.assertEqual(s.trader.ew_by_struct["CLIFF_STRUCTURE"].tier3_base_lock, 3.0)

    def test_shadow_w_account(self):         # 12/21 用户定：影子组 W，墙体迁移同向不开仓，不推 Discord
        from notify import DiscordNotifier
        self._notifier = DiscordNotifier("")
        try:
            acc = {a.name: a for a in self.build(live_parallel_legacy=False, live_shadow_no_mig_aligned=True)}
        finally:
            self._notifier = None
        self.assertEqual(sorted(acc), ["A", "B", "W"])
        w, b = acc["W"], acc["B"]
        self.assertIsNone(w.trader.notifier)
        self.assertEqual(w.tickers, b.tickers)
        self.assertEqual(w.cfg.trades_csv, "live/trades_2026-11-16_W.csv")
        self.assertEqual(w.cfg.position_id_prefix, "W")
        self.assertTrue(w.cfg.bl_skip_migration_aligned)
        self.assertFalse(b.cfg.bl_skip_migration_aligned)
        self.assertIsNone(w.cfg.bl_exit_overrides_by_structure)   # 出场与 B 相同

    def test_switch_off(self):
        self.assertEqual(sorted(a.name for a in self.build(live_parallel_legacy=False)), ["A", "B"])

    def test_notional_sizing(self):
        cfg = SystemConfig.load(None)
        t = PaperTrader(cfg)
        self.assertEqual(t._contracts(1.00), cfg.contracts_per_trade)    # 旧规则原口径
        cfg.legacy_notional_sizing = True
        self.assertEqual(t._contracts(1.00), 7)    # $100 → 7 张（≈ $650，与 baseline 同规则）
        self.assertEqual(t._contracts(3.00), 2)
        self.assertEqual(t._contracts(9.00), 1)


if __name__ == "__main__":
    unittest.main()
