"""实盘进程中途重启接续（12/03 用户要求）：随时存盘 → 重启后恢复持仓、出场状态、编号、冷却期与当日交易明细。
用 10/19 NVDA 存档快照按实盘主循环顺序跑两遍：一遍不间断，一遍在持仓中途"杀掉进程"再新建账户接着跑，结果必须完全一致（0 配额）。
python3 -m unittest tests.test_restart_resume -v"""
from __future__ import annotations

import csv
import datetime as dt
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import SystemConfig, et_datetime   # noqa: E402
from tests.test_baseline_live import DAY, FakeClient   # noqa: E402


def _cfg(tmp):
    cfg = SystemConfig.load(None)
    cfg.intraday_rules = "baseline"
    cfg.flow_record = False
    cfg.trades_csv = os.path.join(tmp, f"trades_{DAY}.csv")
    return cfg


def _new_account(cfg, client):
    from main import LiveAccount, QuoteBook
    from baseline import parity_spot
    acct = LiveAccount("B", cfg, client, [], None, "B")
    quotes = QuoteBook(client)
    acct.trader.quote_provider = quotes.get
    acct.engine.spot_override = lambda pos, now: parity_spot(pos.contract_symbol, lambda s: quotes.cache.get(s.split(":")[-1]))
    return acct, quotes


def _run(frames, tmp, kill_after_open: bool):
    """按实盘顺序喂快照；kill_after_open=True 时，第一次出现持仓后的下一次盯仓前丢掉账户对象（模拟进程被杀），新建账户接着跑。"""
    from baseline import pair_symbol
    from main import finish_day
    cfg = _cfg(tmp)
    client = FakeClient()
    client.quota_summary = lambda: "fake"
    acct, quotes = _new_account(cfg, client)
    killed = restored = 0
    for label, payload in frames.items():
        now = label + dt.timedelta(minutes=5, seconds=25)
        if now.hour >= 16:
            break
        syms = [p.contract_symbol for p in acct.trader.open_positions()]
        quotes.new_round(syms + [pair_symbol(s) for s in syms])
        acct.engine.on_snapshot("NVDA", payload, now)
        acct.engine.flush(now)
        if kill_after_open and not killed and acct.trader.open_positions():
            killed = 1
            acct, quotes = _new_account(cfg, client)        # 重启：新进程、新对象，只靠存盘
            restored = acct.restored
        for k in range(1, 5):
            tm = now + dt.timedelta(minutes=k)
            syms = [p.contract_symbol for p in acct.trader.open_positions()]
            if syms:
                quotes.new_round(syms + [pair_symbol(s) for s in syms])
                acct.engine.mark_open(tm)
    finish_day(cfg, acct.engine, acct.trader, client, et_datetime(DAY, "16:00"))
    with open(cfg.trades_csv, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return acct, rows, killed, restored


class TestRestartResume(unittest.TestCase):
    def setUp(self):
        from baseline_frames import merged_frames
        self.frames = merged_frames(SystemConfig.load(None), DAY, "NVDA")
        if not self.frames:
            self.skipTest("没有 10/19 存档")

    def test_restart_mid_position_matches_uninterrupted(self):
        a0, rows0, _, _ = _run(self.frames, tempfile.mkdtemp(), kill_after_open=False)
        a1, rows1, killed, restored = _run(self.frames, tempfile.mkdtemp(), kill_after_open=True)
        self.assertEqual(killed, 1, "10/19 NVDA 应出现持仓，才能测中途重启")
        self.assertGreaterEqual(restored, 1)
        key = lambda p: (p.position_id, p.contract_symbol, p.entry_time, p.exit_time, p.exit_reason,
                         round(p.realized_pnl, 4), round(p.peak_roi_pct, 4))
        self.assertEqual([key(p) for p in a1.trader.positions], [key(p) for p in a0.trader.positions])
        self.assertEqual(rows1, rows0)
        ids = [r["position_id"] for r in rows1]
        self.assertEqual(len(ids), len(set(ids)), "交易明细不能重复")

    def test_closed_trades_written_during_day(self):
        """每轮存盘时，新平仓的交易立即追加进交易明细（不用等收盘）；收盘再导出不重复。"""
        from baseline import pair_symbol
        tmp = tempfile.mkdtemp()
        cfg = _cfg(tmp)
        client = FakeClient()
        acct, quotes = _new_account(cfg, client)
        first_close_seen = None
        for label, payload in self.frames.items():
            now = label + dt.timedelta(minutes=5, seconds=25)
            if now.hour >= 16:
                break
            syms = [p.contract_symbol for p in acct.trader.open_positions()]
            quotes.new_round(syms + [pair_symbol(s) for s in syms])
            acct.engine.on_snapshot("NVDA", payload, now)
            acct.engine.flush(now)
            for k in range(1, 5):
                syms = [p.contract_symbol for p in acct.trader.open_positions()]
                if syms:
                    quotes.new_round(syms + [pair_symbol(s) for s in syms])
                    acct.engine.mark_open(now + dt.timedelta(minutes=k))
            if first_close_seen is None and any(not p.is_open for p in acct.trader.positions):
                first_close_seen = now
                with open(cfg.trades_csv, encoding="utf-8-sig") as f:
                    self.assertEqual(len(list(csv.DictReader(f))), 1)
        if first_close_seen is None:
            self.skipTest("10/19 NVDA 盘中没有平仓")
        n = sum(1 for p in acct.trader.positions if not p.is_open)
        acct.trader.export_trades_csv(append=True)
        acct.trader.export_trades_csv(append=True)
        with open(cfg.trades_csv, encoding="utf-8-sig") as f:
            self.assertEqual(len(list(csv.DictReader(f))), n)

    def test_state_path_and_new_day(self):
        from main import state_path_for
        self.assertEqual(state_path_for("live/trades_2026-12-03_S.csv"), os.path.join("live", "state_2026-12-03_S.pkl"))
        self.assertEqual(state_path_for("live/trades_2026-12-03.csv"), os.path.join("live", "state_2026-12-03.pkl"))
        tmp = tempfile.mkdtemp()           # 没有存盘文件 = 新的一天，从 0001 开始
        acct, _ = _new_account(_cfg(tmp), FakeClient())
        self.assertEqual(acct.restored, 0)
        self.assertEqual(next(acct.trader._ids), 1)

    def test_corrupt_state_starts_fresh(self):
        from main import state_path_for
        tmp = tempfile.mkdtemp()
        cfg = _cfg(tmp)
        with open(state_path_for(cfg.trades_csv), "wb") as f:
            f.write(b"not a pickle")
        acct, _ = _new_account(cfg, FakeClient())
        self.assertEqual(acct.restored, 0)
        self.assertEqual(acct.trader.positions, [])


if __name__ == "__main__":
    unittest.main()
