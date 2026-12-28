"""12/28 用户定：行权价从期权链全部挂牌行权价里挑（rules_registry: strike_chain）。0 配额、不联网。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import SystemConfig, et_datetime  # noqa: E402
from paper_trader import PaperTrader  # noqa: E402
from test_trading_rules import FRI, signal  # noqa: E402
from yhs_client import YHSApiError  # noqa: E402

NOW = et_datetime(FRI, "10:00")
HM = [70.0, 75.0, 77.5, 80.0, 82.0, 82.5, 85.0, 88.75, 90.0]          # Heatmap 只列部分行权价
HM_PUT = [75.0, 77.5, 80.0, 82.5, 85.0, 86.0, 87.5, 90.0]


class ChainClient:
    """返回真实接口字段（strike_usd / right / bid_usd / ask_usd）的假期权链。"""
    def __init__(self, strikes, fail=False, no_quote=()):
        self.strikes, self.fail, self.no_quote, self.calls = strikes, fail, no_quote, 0

    def get(self, path, params=None):
        self.calls += 1
        if self.fail:
            raise YHSApiError(429, "RATE_LIMITED", "x", path)
        rows = []
        for k in self.strikes:
            for r in "CP":
                row = {"contract_symbol": f"AAA261231{r}{int(round(k * 1000)):08d}", "strike_usd": k, "right": r, "delta": 0.5}
                if k not in self.no_quote:
                    row.update(bid_usd=1.0, ask_usd=1.05)
                rows.append(row)
        return {"data": {"contracts": rows}}


class StrikeFromChainTest(unittest.TestCase):
    def trader(self, quote=None, **kw):
        cfg = SystemConfig(**kw)
        cfg.use_real_option_pricing = False
        t = PaperTrader(cfg)
        t.quote_provider = lambda sym: quote if quote is not None else {"bid": 1.0, "ask": 1.05, "mid": 1.025}
        return t

    def test_call_picks_strike_missing_from_heatmap(self):
        # Heatmap 只列 80 / 82.5 / 85，期权链还有 83.5 / 84：虚值上限 84.42，离节点 88.75 最近的是 84
        sig = signal("C", 84.0, 82.0, 88.75, strikes=HM)
        chain = ChainClient([80.0, 82.5, 83.5, 84.0, 85.0, 88.75])
        self.assertEqual(self.trader().open_position(chain, sig, NOW).strike, 84.0)
        old = self.trader(strike_from_chain=False)
        self.assertEqual(old.open_position(ChainClient([80.0, 82.5, 83.5, 84.0, 85.0]), sig, NOW).strike, 82.5)

    def test_put_side(self):
        sig = signal("P", 84.0, 86.0, 80.0, strikes=HM_PUT)       # 下限 83.58
        p = self.trader().open_position(ChainClient([80.0, 83.5, 83.75, 84.0, 85.0]), sig, NOW)
        self.assertEqual(p.strike, 83.75)

    def test_otm_cap_and_near_node(self):
        ks = [99.0, 99.5, 100.0, 100.5, 101.0, 102.0]
        self.assertEqual(self.trader().open_position(ChainClient(ks), signal("C", 100.0, 98.0, 105.0), NOW).strike, 100.5)
        # 节点本身就在上限以内：买节点
        self.assertEqual(self.trader().open_position(ChainClient(ks), signal("C", 100.4, 98.0, 100.0), NOW).strike, 100.0)

    def test_chain_failure_keeps_heatmap_listed_strike(self):
        sig = signal("C", 84.0, 82.0, 88.75, strikes=HM)
        self.assertEqual(self.trader().open_position(ChainClient([], fail=True), sig, NOW).strike, 82.5)

    def test_unquoted_contract_is_not_swapped(self):
        # 挑中的合约在期权链里没有报价：不换成别的行权价，由实时报价决定开不开
        sig = signal("C", 84.0, 82.0, 88.75, strikes=HM)
        chain = ChainClient([82.5, 84.0], no_quote=(84.0,))
        p = self.trader().open_position(chain, sig, NOW)
        self.assertEqual((p.strike, p.entry_option_price), (84.0, 1.05))
        t = self.trader(); t.quote_provider = lambda sym: None
        self.assertIsNone(t.open_position(chain, sig, NOW))

    def test_accounts_share_one_chain(self):
        sig = signal("C", 84.0, 82.0, 88.75, strikes=HM)
        for fail, want in ((False, 84.0), (True, 82.5)):
            chain, shared = ChainClient([82.5, 84.0], fail=fail), {}
            got = []
            for _ in "BSW":
                t = self.trader(); t.chain_cache = shared
                got.append(t.open_position(chain, sig, NOW).strike)
                chain.fail = False                  # B 失败后接口恢复，S / W 也要与 B 同一张合约
            self.assertEqual((got, chain.calls), ([want] * 3, 1))

    def test_atm_mode_unchanged(self):
        t = self.trader(); t.cfg.strike_mode = "atm"
        sig = signal("C", 84.0, 82.0, 88.75, strikes=HM)
        self.assertEqual(t.open_position(ChainClient([82.5, 84.0, 85.0]), sig, NOW).strike, 85.0)


if __name__ == "__main__":
    unittest.main()
