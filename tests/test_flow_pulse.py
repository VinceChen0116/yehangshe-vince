"""Flow Pulse 点火识别（flow_pulse.py，规则 v1.0：docs/FLOW_PULSE_IGNITION_RULES.md）。纯计算、不联网。
python3 -m unittest tests.test_flow_pulse -v"""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import flow_pulse as fp   # noqa: E402
from flow_pulse import (CALL, PUT, NEUTRAL, REVERSAL_CONFIRMED, SAMPLED, FULL_TAPE, TREND_IGNITION,  # noqa: E402
                        TREND_WATCH, WARMING, Bar, Features, Flow, FlowPulse, GexSnap, Params)

T0 = dt.datetime(2026, 12, 18, 10, 30, tzinfo=fp.ET)   # 时间片 t
SPOT = 6000.0


def at(sec: float) -> dt.datetime:
    return T0 + dt.timedelta(seconds=sec)


def flow(sec, right="C", side="at_ask", strike=SPOT, prem=100_000, n=10, sweep=False, contract=None):
    return Flow(time=at(sec), right=right, side=side, strike=strike, premium_usd=prem, contracts=n,
                has_sweep=sweep, contract=contract or f"{right}{strike}{sec}")


def flat_bars(price=SPOT, n=10, end_sec=0):
    """以 t + end_sec 收完的 n 根平价 1m bar。"""
    return [Bar(time=at(end_sec - 60 * (i + 1)), close=price, high=price, low=price) for i in range(n)][::-1]


def feat(**kw) -> Features:
    """直接构造特征（测 gate / 状态逻辑用）。默认：spot 6000、无 flow、非尾盘、非负 gamma。"""
    base = Features(t=T0, spot=SPOT, anchor_spot=SPOT)
    sweeps = kw.pop("sweeps", None)
    # 测试里只给 bounce_pts 时，上弹 / 下弹都按它；只给 band_count_10m 时，张数也按它
    if "bounce_pts" in kw:
        kw.setdefault("bounce_up", kw["bounce_pts"])
        kw.setdefault("bounce_down", kw["bounce_pts"])
    if "band_count_10m" in kw:
        kw.setdefault("band_contracts_10m", kw["band_count_10m"])
    # 保持 delta_3m = ratio_5m − ratio_5m_prev_3m（与 compute_features 一致）：给了 delta 就反推前 3 分钟基准
    r5 = kw.get("ratio_5m", 0.0)
    if "delta_3m" in kw:
        kw["ratio_5m_prev_3m"] = r5 - kw["delta_3m"]
    else:
        kw["delta_3m"] = r5 - kw.get("ratio_5m_prev_3m", 0.0)
    f = replace(base, **kw)
    if sweeps is not None:
        f.sweeps_4m = dict(sweeps)
    return f


def call_ignition_feat(**kw) -> Features:
    """Call 方向四道 gate 都打满附近：G1 30、G2 25、G3 25、G4 10；Put 0 分（金额 / 加速只给同向一边）。"""
    d = dict(ratio_60s=0.5, fast_net_60s=200_000, fast_classified_60s=400_000, vol_accel=1.6,
             ratio_5m=0.3, delta_3m=0.3, band_count_10m=30, band_imb_10m=0.4,
             sweeps={CALL: 3, PUT: 0}, spot_move=3.0, bounce_pts=3.0)
    d.update(kw)
    return feat(**d)


def put_ignition_feat(**kw) -> Features:
    d = dict(ratio_60s=-0.5, fast_net_60s=-200_000, fast_classified_60s=400_000, vol_accel=1.6,
             ratio_5m=-0.3, delta_3m=-0.3, band_count_10m=30, band_imb_10m=-0.4,
             sweeps={CALL: 0, PUT: 3}, spot_move=-3.0, bounce_pts=3.0, short_gamma=True, net_gex=-1e9)
    d.update(kw)
    return feat(**d)


# ============================================================================== §2.1 方向
class SideAndDirectionTest(unittest.TestCase):
    def test_classify_side(self):
        for s in ("at_ask", "above_ask", "ask", "AT_ASK", "above_mid", "above_bid"):
            self.assertEqual(fp.classify_side(s), "buy", s)
        for s in ("at_bid", "below_bid", "bid", "below_mid", "below_ask"):
            self.assertEqual(fp.classify_side(s), "sell", s)
        for s in (None, "", "mid", "at_mid", "unknown"):
            self.assertIsNone(fp.classify_side(s), s)

    def test_exact_names_win_over_substring(self):
        # below_ask 含 "ask"、above_bid 含 "bid"，但规则把它们分别列为 sell / buy
        self.assertEqual(fp.classify_side("below_ask"), "sell")
        self.assertEqual(fp.classify_side("above_bid"), "buy")

    def test_direction_table(self):
        self.assertEqual(fp.flow_direction(flow(0, "C", "at_ask")), 1)
        self.assertEqual(fp.flow_direction(flow(0, "C", "at_bid")), -1)
        self.assertEqual(fp.flow_direction(flow(0, "P", "at_ask")), -1)
        self.assertEqual(fp.flow_direction(flow(0, "P", "at_bid")), 1)
        self.assertEqual(fp.flow_direction(flow(0, "C", "mid")), 0)
        self.assertEqual(fp.flow_direction(flow(0, "X", "at_ask")), 0)

    def test_unclassified_flow_ignored(self):
        bars = flat_bars()
        a = fp.compute_features(T0, [flow(-10, prem=100_000)], bars, [])
        b = fp.compute_features(T0, [flow(-10, prem=100_000), flow(-5, side="mid", prem=900_000)], bars, [])
        self.assertEqual(a.fast_classified_60s, b.fast_classified_60s)
        self.assertEqual(a.ratio_60s, b.ratio_60s)


class RoundingTest(unittest.TestCase):
    def test_half_up(self):
        self.assertEqual([fp.rnd(x) for x in (0.49, 0.5, 1.5, 2.5, 7.0, -0.5, -2.5)], [0, 1, 2, 3, 7, -1, -3])

    def test_g3_half_rounds_up(self):
        # 0.07 / 0.35 × 25 = 5.0；0.077 / 0.35 × 25 = 5.5 → 6
        f = feat(band_count_10m=20, band_imb_10m=0.077)
        self.assertEqual(fp.gate_scores(f, CALL, SAMPLED)["G3"], 6)


# ============================================================================== §3 窗口与不读未来
class WindowTest(unittest.TestCase):
    def test_fast_window_boundaries(self):
        bars = flat_bars()
        flows = [flow(-60, prem=1), flow(-59.9, prem=10), flow(0, prem=100), flow(0.1, prem=1000)]
        ft = fp.compute_features(T0, flows, bars, [])
        self.assertEqual(ft.fast_classified_60s, 110)   # t−60 不含、t 含、t 之后不含

    def test_strike_bands(self):
        bars = flat_bars()
        k_in, k_out = SPOT * 1.006, SPOT * 1.0061
        ft = fp.compute_features(T0, [flow(-10, strike=k_in, prem=10), flow(-10, strike=k_out, prem=100)], bars, [])
        self.assertEqual(ft.fast_classified_60s, 10)
        # 5 分钟 ATM 只看 ±0.4%：+0.5% 的行权价不进
        ft = fp.compute_features(T0, [flow(-100, strike=SPOT * 1.005)], bars, [])
        self.assertEqual(ft.ratio_5m, 0.0)
        ft = fp.compute_features(T0, [flow(-100, strike=SPOT * 1.004)], bars, [])
        self.assertEqual(ft.ratio_5m, 1.0)

    def test_prev_window(self):
        bars = flat_bars()
        flows = [flow(-480, prem=1), flow(-479, right="P", prem=10), flow(-180, prem=30), flow(-179, prem=1000)]
        ft = fp.compute_features(T0, flows, bars, [])
        # 前 3 分钟基准 (t−480, t−180]：Put buy −10、Call buy +30 → (30−10)/40
        self.assertAlmostEqual(ft.ratio_5m_prev_3m, 0.5)

    def test_future_data_ignored(self):
        bars = flat_bars(n=12, end_sec=120)    # 多给两根 t 之后才收完的 bar
        gex = [GexSnap(at(-30), net_gex=5e8, nodes=(6100,)), GexSnap(at(10), net_gex=-5e8, nodes=(SPOT,))]
        base = [flow(-30, prem=80_000)]
        a = fp.compute_features(T0, base, bars, gex)
        b = fp.compute_features(T0, base + [flow(5, right="P", prem=9e6, sweep=True)], bars, gex)
        self.assertEqual(a, b)
        self.assertFalse(a.short_gamma)        # 用的是 t−30 的快照，不是 t+10 的
        self.assertFalse(a.near_node)

    def test_near_node_uses_strike_step_for_stocks(self):
        # $100 个股、行权价间距 $1：节点在 $100.8，0.15% 只有 $0.15，按一档 $1 算靠近
        bars = [Bar(at(-60 * (i + 1)), 100.0, 100.0, 100.0) for i in range(6)]
        g = [GexSnap(at(-10), net_gex=1, nodes=(100.8,), strike_step=1.0)]
        self.assertTrue(fp.compute_features(T0, [], bars, g).near_node)
        g = [GexSnap(at(-10), net_gex=1, nodes=(101.2,), strike_step=1.0)]
        self.assertFalse(fp.compute_features(T0, [], bars, g).near_node)
        g = [GexSnap(at(-10), net_gex=1, nodes=(100.8,))]          # 不知道间距 → 只用 0.15%
        self.assertFalse(fp.compute_features(T0, [], bars, g).near_node)

    def test_near_node_spx_keeps_pct(self):
        # SPX 6000、间距 5：0.15% = 9 点 > 5 点，按 9 点
        bars = flat_bars()
        g = [GexSnap(at(-10), net_gex=1, nodes=(SPOT + 8.9,), strike_step=5.0)]
        self.assertTrue(fp.compute_features(T0, [], bars, g).near_node)
        g = [GexSnap(at(-10), net_gex=1, nodes=(SPOT + 9.1,), strike_step=5.0)]
        self.assertFalse(fp.compute_features(T0, [], bars, g).near_node)

    def test_strike_step(self):
        self.assertEqual(fp.strike_step([95, 96, 97, 97.5, 98, 99, 100, 101, 102, 105, 110], 100), 1.0)
        self.assertEqual(fp.strike_step(range(5800, 6205, 5), 6000), 5.0)
        self.assertEqual(fp.strike_step([50, 60, 70], 100), 10.0)   # 现价附近不够两档：用全部
        self.assertEqual(fp.strike_step([100], 100), 0.0)
        self.assertEqual(fp.near_node_limit(6000, 5, 0.0015), 9.0)
        self.assertEqual(fp.near_node_limit(100, 1, 0.0015), 1.0)

    def test_near_node_param(self):
        bars = flat_bars()
        gex = [GexSnap(at(-10), net_gex=1, nodes=(SPOT * 1.002,))]
        self.assertFalse(fp.compute_features(T0, [], bars, gex).near_node)
        self.assertTrue(fp.compute_features(T0, [], bars, gex, Params(near_node_pct=0.002)).near_node)

    def test_requires_tz(self):
        with self.assertRaises(ValueError):
            fp.compute_features(dt.datetime(2026, 12, 18, 10, 30), [], [], [])


# ============================================================================== §6 价格
class PriceTest(unittest.TestCase):
    def test_spot_from_last_completed_bar(self):
        bars = [Bar(at(-120), 6000, 6001, 5999), Bar(at(-60), 6002, 6003, 6001), Bar(at(-30), 6050, 6060, 6040)]
        ft = fp.compute_features(T0, [], bars, [])
        self.assertEqual(ft.spot, 6002)        # t−30 开始的 bar 要到 t+30 才收完，不能用

    def test_move_and_bounce(self):
        # 12/22 用户定：足 5 分钟——6003（10:29 那根）对比 5990（10:24 那根）；反弹只看其后 5 根
        closes = [5990, 6000, 5996, 5998, 6004, 6003]
        bars = [Bar(at(-360 + 60 * i), c, c + 1, c - 1) for i, c in enumerate(closes)]
        bars = [Bar(at(-420), 5900, 6100, 5800)] + bars   # 更早的 bar 不算
        for t in (at(0), at(30)):                         # 整分钟、半分钟量的是同一段
            ft = fp.compute_features(t, [], bars, [])
            self.assertEqual((ft.anchor_spot, ft.spot, ft.spot_move), (5990, 6003, 13))
            self.assertEqual((ft.bounce_up, ft.bounce_down), (6003 - 5995, 6005 - 6003))
            self.assertEqual(ft.bounce_pts, 8)

    def test_anchor_at_open_does_not_use_yesterday(self):
        old = [Bar(at(-86400 - 60 * i), 5000, 5001, 4999) for i in range(12)]
        bars = old + [Bar(at(-120), 6000, 6001, 5999), Bar(at(-60), 6004, 6005, 6003)]
        ft = fp.compute_features(T0, [], bars, [])
        self.assertEqual((ft.anchor_spot, ft.spot_move), (6000, 4))     # 不足 5 分钟：窗口内第一根
        self.assertEqual(fp.compute_features(T0, [], bars[-1:], []).spot_move, 0)

    def test_anchor_bar_missing(self):
        bars = [Bar(at(-60 * k), 6000 + k, 6010, 5990) for k in (7, 5, 4, 3, 2, 1)]    # 缺 t−360s 那根
        self.assertEqual(fp.compute_features(T0, [], bars, []).anchor_spot, 6007)      # 用再早 1 分钟的

    def test_no_bars_no_flow_features(self):
        ft = fp.compute_features(T0, [flow(-5)], [], [])
        self.assertEqual(ft.spot, 0)
        self.assertEqual(ft.fast_classified_60s, 0)

    def test_tail_session(self):
        # 12/21 用户定：收盘前 30 分钟（含 15:30 整）
        self.assertFalse(fp.compute_features(at(0).replace(hour=15, minute=29, second=59), [], [], []).tail_session)
        self.assertTrue(fp.compute_features(at(0).replace(hour=15, minute=30), [], [], []).tail_session)
        self.assertFalse(fp.compute_features(at(0).replace(hour=15, minute=0), [], [], []).tail_session)
        # 半日市 13:00 收盘：12:30 起算尾盘
        half = Params(close_hhmm="13:00")
        self.assertFalse(fp.compute_features(at(0).replace(hour=12, minute=29), [], [], [], half).tail_session)
        self.assertTrue(fp.compute_features(at(0).replace(hour=12, minute=30), [], [], [], half).tail_session)


# ============================================================================== §3 原始量
class RawFeatureTest(unittest.TestCase):
    def test_fast_net_and_vol_accel(self):
        bars = flat_bars()
        flows = [flow(-200, n=10), flow(-150, n=10), flow(-30, n=20, prem=50_000),
                 flow(-20, right="P", n=10, prem=30_000)]
        ft = fp.compute_features(T0, flows, bars, [])
        self.assertEqual(ft.fast_net_60s, 20_000)
        self.assertEqual(ft.fast_classified_60s, 80_000)
        self.assertAlmostEqual(ft.ratio_60s, 0.25)
        self.assertEqual(ft.contracts_60s, 30)
        self.assertAlmostEqual(ft.contracts_5m_avg_per_min, 50 / 5)
        self.assertAlmostEqual(ft.vol_accel, 3.0)

    def test_band_imbalance_and_count(self):
        bars = flat_bars()
        flows = [flow(-100 - i, n=3) for i in range(15)] + [flow(-50 - i, right="P", n=1) for i in range(5)]
        ft = fp.compute_features(T0, flows, bars, [])
        self.assertEqual(ft.band_count_10m, 20)
        self.assertEqual(ft.band_contracts_10m, 50)
        self.assertAlmostEqual(ft.band_imb_10m, (45 - 5) / 50)

    def test_bidask_premiums_and_sell_sweeps(self):
        bars = flat_bars()
        flows = [flow(-10, "C", "at_ask", prem=1), flow(-10, "C", "at_bid", prem=2, sweep=True, contract="c1"),
                 flow(-20, "C", "below_ask", prem=4, sweep=True, contract="c1"),
                 flow(-30, "C", "at_bid", prem=8, sweep=True, contract="c2"),
                 flow(-10, "P", "at_ask", prem=16), flow(-10, "P", "at_bid", prem=32, sweep=True, contract="p1"),
                 flow(-200, "P", "at_bid", prem=64, sweep=True, contract="p2"),   # 3 分钟外
                 flow(-10, "C", "at_bid", prem=128, strike=SPOT * 1.5)]          # 3 分钟买卖权利金不限行权价
        ft = fp.compute_features(T0, flows, bars, [])
        self.assertEqual(ft.call_buy_premium_3m, 1)
        self.assertEqual(ft.call_sell_premium_3m, 2 + 4 + 8 + 128)
        self.assertEqual(ft.put_buy_premium_3m, 16)
        self.assertEqual(ft.put_sell_premium_3m, 32)
        self.assertEqual(ft.call_sell_sweeps_3m, 2)    # c1 去重
        self.assertEqual(ft.put_sell_sweeps_3m, 1)

    def test_sweeps_4m_dedup_by_contract_and_direction(self):
        bars = flat_bars()
        flows = [flow(-10, "C", sweep=True, contract="a"), flow(-20, "C", sweep=True, contract="a"),
                 flow(-30, "C", sweep=True, contract="b"), flow(-40, "P", "at_bid", sweep=True, contract="c"),
                 flow(-50, "P", sweep=True, contract="d"), flow(-240, "C", sweep=True, contract="e"),
                 flow(-60, "C", sweep=False, contract="f")]
        ft = fp.compute_features(T0, flows, bars, [])
        self.assertEqual(ft.sweeps_4m[CALL], 3)        # a、b + Put sell 的 c；t−240 的 e 在窗口外
        self.assertEqual(ft.sweeps_4m[PUT], 1)

    def test_gex_and_node(self):
        bars = flat_bars()
        gex = [GexSnap(at(-100), net_gex=-1, nodes=(5000, 5100, SPOT * 1.0015, SPOT))]
        ft = fp.compute_features(T0, [], bars, gex)
        self.assertTrue(ft.short_gamma)
        self.assertTrue(ft.near_node)                  # 第三大节点在 0.15% 内
        gex = [GexSnap(at(-100), net_gex=1, nodes=(5000, 5100, 5200, SPOT))]   # 第四个不算
        ft = fp.compute_features(T0, [], bars, gex)
        self.assertFalse(ft.short_gamma)
        self.assertFalse(ft.near_node)


# ============================================================================== §4 四道 gate
class GateTest(unittest.TestCase):
    def g(self, side, **kw):
        return fp.gate_scores(feat(**kw), side, SAMPLED)

    def test_g1_parts(self):
        s = self.g(CALL, ratio_60s=0.225, fast_net_60s=60_000, vol_accel=1.15)
        self.assertEqual(s["detail"]["g1_base"], 8)    # 0.225 / 0.45 × 16
        self.assertEqual(s["detail"]["g1_amount"], 5)
        self.assertEqual(s["detail"]["g1_accel"], 4)
        self.assertEqual(s["G1"], 17)
        # Put 方向：比例分 0，金额与加速照拿（规则用 abs）
        p = self.g(PUT, ratio_60s=0.225, fast_net_60s=60_000, vol_accel=1.15)
        self.assertEqual((p["detail"]["g1_base"], p["G1"]), (0, 0))    # 逆向：金额、加速也不给

    def test_g1_amount_and_accel_tiers(self):
        for net, want in ((1, 1), (19_999, 1), (20_000, 3), (60_000, 5), (150_000, 8)):
            self.assertEqual(self.g(CALL, fast_net_60s=net, ratio_60s=0.1)["detail"]["g1_amount"], want, net)
        for v, want in ((0.89, 0), (0.9, 2), (1.15, 4), (1.5, 6)):
            self.assertEqual(self.g(CALL, vol_accel=v, fast_net_60s=1, ratio_60s=0.1)["detail"]["g1_accel"], want, v)
        # 金额 / 加速只给同向一边：净流看跌 → Call 的 G1 全为 0，Put 拿
        self.assertEqual(self.g(CALL, fast_net_60s=-150_000, ratio_60s=-0.5, vol_accel=2)["G1"], 0)
        p = self.g(PUT, fast_net_60s=-150_000, ratio_60s=-0.5, vol_accel=2)
        self.assertEqual((p["detail"]["g1_amount"], p["detail"]["g1_accel"]), (8, 6))
        # 净额为正但比例 ≤ 0（理论上同号，防御）→ 0
        self.assertEqual(self.g(CALL, fast_net_60s=0, ratio_60s=0.5)["G1"], 0)

    def test_g1_cap(self):
        self.assertEqual(self.g(CALL, ratio_60s=1, fast_net_60s=1e6, vol_accel=9)["G1"], 30)

    def test_g2_static_cap_and_delta(self):
        s = self.g(CALL, ratio_5m=0.25, delta_3m=0.25)
        self.assertEqual((s["detail"]["g2_static"], s["detail"]["g2_delta"], s["G2"]), (11, 14, 25))
        s = self.g(CALL, ratio_5m=0.25, delta_3m=0.0, tail_session=True)
        self.assertEqual(s["detail"]["g2_static"], 5)
        s = self.g(PUT, ratio_5m=0.25, delta_3m=0.25)
        self.assertEqual(s["G2"], 0)
        s = self.g(PUT, ratio_5m=-0.125, delta_3m=-0.125)
        self.assertEqual((s["detail"]["g2_static"], s["detail"]["g2_delta"]), (6, 7))   # 5.5 四舍五入 → 6

    def test_g3_contract_gate(self):
        # 门槛是张数 ≥ 20（不是笔数）
        self.assertEqual(self.g(CALL, band_count_10m=3, band_contracts_10m=20, band_imb_10m=0.35)["G3"], 25)
        self.assertEqual(self.g(CALL, band_count_10m=30, band_contracts_10m=19, band_imb_10m=0.35)["G3"], 0)

    def test_g3_count_gate(self):
        self.assertEqual(self.g(CALL, band_count_10m=19, band_imb_10m=1)["G3"], 0)
        self.assertEqual(self.g(CALL, band_count_10m=20, band_imb_10m=0.35)["G3"], 25)
        self.assertEqual(self.g(CALL, band_count_10m=20, band_imb_10m=0.14)["G3"], 10)
        self.assertEqual(self.g(PUT, band_count_10m=20, band_imb_10m=0.35)["G3"], 0)

    def test_g4_sweep_tiers(self):
        for n, want in ((0, 0), (1, 3), (2, 7), (3, 10), (5, 10)):
            self.assertEqual(self.g(CALL, sweeps={CALL: n, PUT: 0})["detail"]["g4_sweep"], want, n)

    def test_g4_gamma_and_node(self):
        # 负 gamma、靠近节点只给 60 秒净资金流同向的一边
        self.assertEqual(self.g(CALL, short_gamma=True, fast_net_60s=1)["detail"]["g4_gamma"], 5)
        self.assertEqual(self.g(PUT, short_gamma=True, fast_net_60s=1)["detail"]["g4_gamma"], 0)
        self.assertEqual(self.g(PUT, short_gamma=True, fast_net_60s=-1)["detail"]["g4_gamma"], 5)
        self.assertEqual(self.g(CALL, short_gamma=True, fast_net_60s=0)["detail"]["g4_gamma"], 0)
        # 节点分还要求 abs(ratio_60s) ≥ g4_node
        self.assertEqual(self.g(CALL, near_node=True, ratio_60s=0.14, fast_net_60s=1)["detail"]["g4_node"], 0)
        self.assertEqual(self.g(CALL, near_node=True, ratio_60s=0.15, fast_net_60s=1)["detail"]["g4_node"], 5)
        self.assertEqual(self.g(PUT, near_node=True, ratio_60s=0.9, fast_net_60s=1)["detail"]["g4_node"], 0)
        self.assertEqual(self.g(CALL, near_node=False, ratio_60s=0.9, fast_net_60s=1)["detail"]["g4_node"], 0)
        # sweep 分不看资金流方向
        self.assertEqual(self.g(PUT, sweeps={CALL: 0, PUT: 3}, fast_net_60s=1)["detail"]["g4_sweep"], 10)

    def test_g4_cap(self):
        s = self.g(CALL, sweeps={CALL: 3, PUT: 0}, short_gamma=False, near_node=True, ratio_60s=0.5,
                   call_buy_premium_3m=1, fast_net_60s=1, put_sell_premium_3m=10)
        # sweep 10 + bid 6（Put 卖盘 > 1.2 × 买盘 且 靠近节点 → put_bid_confirm）+ node 5 = 21 → 20
        self.assertEqual(s["detail"]["g4_bid"], 6)
        self.assertEqual(s["G4"], 20)

    def test_full_tape_thresholds(self):
        s = fp.gate_scores(feat(ratio_60s=0.30, fast_net_60s=1), CALL, FULL_TAPE)
        self.assertEqual(s["detail"]["g1_base"], 16)


class BidConfirmTest(unittest.TestCase):
    def test_bear_confirm_from_call_selling(self):
        f = feat(call_sell_premium_3m=300_000, call_buy_premium_3m=100_000, put_buy_premium_3m=1, fast_net_60s=-1)
        c = fp.bid_confirms(f)
        self.assertTrue(c["call_bid_confirm"])
        self.assertTrue(c[PUT])
        self.assertEqual(fp.gate_scores(f, PUT, SAMPLED)["detail"]["g4_bid"], 7)
        self.assertEqual(fp.gate_scores(f, CALL, SAMPLED)["detail"]["g4_bid"], 0)
        # 60 秒净资金流不是看跌方向：确认成立也不给 Put 加分
        f2 = replace(f, fast_net_60s=1)
        self.assertTrue(fp.bid_confirms(f2)[PUT])
        self.assertEqual(fp.gate_scores(f2, PUT, SAMPLED)["detail"]["g4_bid"], 0)

    def test_call_selling_needs_size_and_ratio(self):
        self.assertFalse(fp.bid_confirms(feat(call_sell_premium_3m=219_999, call_buy_premium_3m=100_000))["call_bid_confirm"])
        self.assertFalse(fp.bid_confirms(feat(call_sell_premium_3m=1_150_000, call_buy_premium_3m=1_000_000))["call_bid_confirm"])
        # 比例是必要条件：sweep ≥ 2 或 靠近节点 只能替代"差额 ≥ 12 万"，不能替代比例
        self.assertFalse(fp.bid_confirms(feat(call_sell_sweeps_3m=2))["call_bid_confirm"])
        self.assertFalse(fp.bid_confirms(feat(near_node=True))["call_bid_confirm"])
        self.assertFalse(fp.bid_confirms(feat(call_sell_premium_3m=100, call_buy_premium_3m=100, near_node=True))["call_bid_confirm"])
        self.assertTrue(fp.bid_confirms(feat(call_sell_premium_3m=121, call_buy_premium_3m=100, call_sell_sweeps_3m=2))["call_bid_confirm"])
        self.assertTrue(fp.bid_confirms(feat(call_sell_premium_3m=121, call_buy_premium_3m=100, near_node=True))["call_bid_confirm"])
        self.assertFalse(fp.bid_confirms(feat(call_sell_premium_3m=121, call_buy_premium_3m=100, call_sell_sweeps_3m=1))["call_bid_confirm"])

    def test_bear_needs_put_buy_or_negative_fast(self):
        self.assertFalse(fp.bid_confirms(feat(call_sell_premium_3m=10, call_sell_sweeps_3m=2))[PUT])
        self.assertTrue(fp.bid_confirms(feat(call_sell_premium_3m=10, call_sell_sweeps_3m=2, fast_net_60s=-1))[PUT])

    def test_bull_bid_safe(self):
        ok = dict(put_sell_premium_3m=300_000, put_buy_premium_3m=100_000, call_buy_premium_3m=1, fast_net_60s=1)
        self.assertTrue(fp.bid_confirms(feat(**ok))[CALL])
        self.assertEqual(fp.gate_scores(feat(**ok), CALL, SAMPLED)["detail"]["g4_bid"], 6)
        self.assertFalse(fp.bid_confirms(feat(**{**ok, "call_buy_premium_3m": 0}))[CALL])
        self.assertFalse(fp.bid_confirms(feat(**{**ok, "fast_net_60s": 0}))[CALL])
        self.assertFalse(fp.bid_confirms(feat(**ok, short_gamma=True, bounce_pts=1.4))[CALL])
        self.assertTrue(fp.bid_confirms(feat(**ok, short_gamma=True, bounce_pts=1.5))[CALL])
        # 只看上弹（现价 − 5 分钟最低）：下弹再大也不算
        self.assertFalse(fp.bid_confirms(feat(**ok, short_gamma=True, bounce_up=0.5, bounce_down=9))[CALL])


# ============================================================================== §5 领先与 gate 确认
class LeadAndGatesTest(unittest.TestCase):
    def test_lead_tie_goes_to_call(self):
        s = fp.classify(feat())
        self.assertEqual((s.lead_side, s.lead_score, s.opp_score), (CALL, 0, 0))

    def test_aligned_gates_need_threshold_and_beat_opp(self):
        s = fp.classify(call_ignition_feat())
        self.assertEqual(s.aligned_gates, 4)
        # 比例去掉后 Call G1 = 0 = Put G1：这一道不算确认（要严格大于对面）
        s = fp.classify(call_ignition_feat(ratio_60s=0.0))
        self.assertEqual(s.gates[CALL]["G1"], s.gates[PUT]["G1"])
        self.assertEqual(s.aligned_gates, 3)

    def test_scores(self):
        s = fp.classify(call_ignition_feat())
        self.assertEqual([s.gates[CALL][k] for k in ("G1", "G2", "G3", "G4")], [30, 25, 25, 10])
        self.assertEqual((s.lead_score, s.opp_score, s.margin), (90, 0, 90))   # 对面不再拿金额 / 加速分


# ============================================================================== §7 点火
class IgnitionTest(unittest.TestCase):
    def test_call_ignition(self):
        self.assertEqual(fp.classify(call_ignition_feat()).state, TREND_IGNITION)

    def test_put_ignition_short_gamma(self):
        s = fp.classify(put_ignition_feat())
        self.assertEqual((s.state, s.lead_side), (TREND_IGNITION, PUT))

    def test_put_needs_breakdown(self):
        f = put_ignition_feat(short_gamma=False, net_gex=1e9)
        self.assertEqual(fp.classify(f).state, TREND_WATCH)
        self.assertEqual(fp.classify(replace(f, spot_move=-6.0)).state, TREND_IGNITION)

    def test_price_structure_required(self):
        self.assertNotEqual(fp.classify(call_ignition_feat(spot_move=2.4)).state, TREND_IGNITION)
        self.assertEqual(fp.classify(call_ignition_feat(spot_move=2.5)).state, TREND_IGNITION)

    def test_gamma_accel_path(self):
        f = call_ignition_feat(spot_move=0.0, short_gamma=True, vol_accel=1.15, sweeps={CALL: 2, PUT: 0})
        s = fp.classify(f)
        self.assertTrue(s.flags["gamma_accel"])
        self.assertEqual(s.state, TREND_IGNITION)
        self.assertNotEqual(fp.classify(replace(f, sweeps_4m={CALL: 1, PUT: 0})).state, TREND_IGNITION)
        self.assertNotEqual(fp.classify(replace(f, short_gamma=False)).state, TREND_IGNITION)

    def test_score_margin_gates(self):
        # 总分不到 65
        f = call_ignition_feat(band_imb_10m=0.0, sweeps={CALL: 0, PUT: 0}, ratio_5m=0.0, delta_3m=0.2)
        s = fp.classify(f)
        self.assertLess(s.lead_score, 65)
        self.assertNotEqual(s.state, TREND_IGNITION)

    def test_margin_below_20_blocks(self):
        f = call_ignition_feat()
        s = fp.classify(f)
        self.assertGreaterEqual(s.margin, 20)
        # 让 Put 拿 G4 sweep 10（净流看涨，Put 拿不到 bid 加分）；Call G4 10 = Put 10 → 这一道 Call 不再确认
        f2 = replace(f, sweeps_4m={CALL: 3, PUT: 3}, call_sell_sweeps_3m=2, call_sell_premium_3m=10, put_buy_premium_3m=1)
        s2 = fp.classify(f2)
        self.assertEqual(s2.gates[PUT]["G4"], 10)
        self.assertEqual(s2.aligned_gates, 3)
        self.assertEqual(s2.state, TREND_IGNITION)       # 90 − 10 = 80 仍够
        # 领先不到 20：对面拿 G2 / G3 / G4
        f3 = replace(f, ratio_5m=0.0, delta_3m=0.0, band_imb_10m=0.0, sweeps_4m={CALL: 0, PUT: 3})
        f3 = replace(f3, ratio_5m_prev_3m=0.0)
        s3 = fp.classify(f3)
        self.assertLess(s3.margin, 65)

    def test_aligned_gates_below_3_blocks(self):
        f = call_ignition_feat(band_count_10m=10, sweeps={CALL: 0, PUT: 0})
        s = fp.classify(f)
        self.assertEqual(s.aligned_gates, 2)
        self.assertNotEqual(s.state, TREND_IGNITION)

    def test_overextended_call_chase(self):
        self.assertNotEqual(fp.classify(call_ignition_feat(spot_move=10.0, short_gamma=True)).state, TREND_IGNITION)
        self.assertNotEqual(fp.classify(call_ignition_feat(spot_move=9.0)).state, TREND_IGNITION)
        self.assertEqual(fp.classify(call_ignition_feat(spot_move=9.0, short_gamma=True)).state, TREND_IGNITION)
        self.assertNotEqual(fp.classify(call_ignition_feat(spot_move=9.0, short_gamma=True, tail_session=True)).state,
                            TREND_IGNITION)
        self.assertEqual(fp.classify(call_ignition_feat(spot_move=8.9)).state, TREND_IGNITION)

    def test_counter_trend_blocks_ignition(self):
        s = fp.classify(call_ignition_feat(spot_move=-4.0, delta_3m=0.0))
        self.assertTrue(s.flags["counter_trend"])
        self.assertNotEqual(s.state, TREND_IGNITION)


# ============================================================================== §8 其他状态
class WatchAndReversalTest(unittest.TestCase):
    def test_watch(self):
        f = feat(ratio_60s=0.5, fast_net_60s=200_000, vol_accel=1.6, ratio_5m=0.3, delta_3m=0.0)
        s = fp.classify(f)
        # Call G1 30、G2 11、Put 0 → 41：不到 50
        self.assertEqual(s.state, NEUTRAL)
        f = replace(f, band_count_10m=30, band_contracts_10m=30, band_imb_10m=0.14)   # + G3 10 → 51，领先 37，三道确认
        s = fp.classify(f)
        self.assertEqual((s.lead_score, s.aligned_gates), (51, 3))
        self.assertEqual(s.state, TREND_WATCH)

    def reversal_feat(self, **kw):
        d = dict(ratio_60s=0.5, fast_net_60s=200_000, vol_accel=1.6, ratio_5m=0.3,
                 delta_3m=0.3, band_count_10m=30, band_imb_10m=0.0, sweeps={CALL: 3, PUT: 0},
                 spot_move=-5.0, bounce_pts=2.0)
        d.update(kw)
        return feat(**d)

    def test_reversal_confirmed(self):
        s = fp.classify(self.reversal_feat())
        self.assertTrue(s.flags["counter_trend"])
        self.assertEqual((s.lead_side, s.lead_score, s.margin), (CALL, 65, 65))
        self.assertEqual(s.state, REVERSAL_CONFIRMED)

    def test_reversal_preconditions(self):
        self.assertNotEqual(fp.classify(self.reversal_feat(bounce_pts=1.4)).state, REVERSAL_CONFIRMED)
        # Call 方向反转只看上弹：下弹大不算
        self.assertNotEqual(fp.classify(self.reversal_feat(bounce_up=1.4, bounce_down=5)).state, REVERSAL_CONFIRMED)
        self.assertEqual(fp.classify(self.reversal_feat(bounce_up=1.5, bounce_down=0)).state, REVERSAL_CONFIRMED)
        self.assertNotEqual(fp.classify(self.reversal_feat(fast_net_60s=-1, ratio_60s=0.5)).state,
                            REVERSAL_CONFIRMED)    # fast_agrees 要求 fast_net 与方向同号
        s = fp.classify(self.reversal_feat(delta_3m=0.09))
        self.assertFalse(s.flags["inflecting"])
        self.assertNotEqual(s.state, REVERSAL_CONFIRMED)
        self.assertTrue(fp.classify(self.reversal_feat(delta_3m=0.10)).flags["inflecting"])
        # fresh_reversal：lead G3 > 8 且对面 G3 不更大、|delta_3m| < 0.40 → 不成立
        s = fp.classify(self.reversal_feat(band_imb_10m=0.2))
        self.assertFalse(s.flags["fresh_reversal"])
        self.assertNotEqual(s.state, REVERSAL_CONFIRMED)
        # |delta_3m| ≥ 0.40 让 fresh_reversal 成立
        self.assertTrue(fp.classify(self.reversal_feat(band_imb_10m=0.2, delta_3m=0.4)).flags["fresh_reversal"])

    def test_reversal_score_branch(self):
        # 总分 < 60 且 fast_rev 不成立 → 不确认
        f = self.reversal_feat(ratio_5m=0.0, delta_3m=0.11, sweeps={CALL: 0, PUT: 0})
        s = fp.classify(f)
        self.assertLess(s.lead_score, 60)
        self.assertNotEqual(s.state, REVERSAL_CONFIRMED)

    def test_fast_rev_confirmed(self):
        # 领先总分 < 60，但 对面 G3 > 领先 G3、fast_rev_lead ≥ 46 且领先 16、G1 ≥ 18、有 sweep
        f = self.reversal_feat(ratio_5m=0.0, delta_3m=0.2, band_imb_10m=-0.2, sweeps={CALL: 2, PUT: 0},
                               vol_accel=1.6)
        s = fp.classify(f)
        self.assertEqual(s.gates[CALL]["G3"], 0)
        self.assertGreater(s.gates[PUT]["G3"], 0)
        self.assertLess(s.lead_score, 60)
        self.assertGreaterEqual(s.flags["fast_rev_lead"], 46)
        self.assertTrue(s.flags["fast_rev_confirmed"])
        self.assertEqual(s.state, REVERSAL_CONFIRMED)
        # 去掉 sweep / bid / 节点 → fast_rev 不成立
        s = fp.classify(replace(f, sweeps_4m={CALL: 0, PUT: 0}))
        self.assertFalse(s.flags["fast_rev_confirmed"])


# ============================================================================== §3 WARMING、§10 事件去重
class EngineTest(unittest.TestCase):
    def strong_call_tape(self, t_sec):
        """t_sec 时刻往前 10 分钟持续的 Call 买盘 + 扫单，价格上行 3 点。"""
        flows = [flow(t_sec - 5 - 15 * i, n=20, prem=60_000, sweep=(i < 3), contract=f"c{i}") for i in range(40)]
        closes = [SPOT + 0.8 * i for i in range(11)]
        bars = [Bar(at(t_sec - 60 * (11 - i)), c, c + 0.2, c - 0.2) for i, c in enumerate(closes)]
        return flows, bars

    def test_warming(self):
        eng = FlowPulse()
        flows, bars = self.strong_call_tape(0)
        s = eng.step(T0, flows, bars, [])
        self.assertEqual(s.state, WARMING)            # 第 1 个时间片
        s = eng.step(at(30), flows, bars, [])
        self.assertNotEqual(s.state, WARMING)

    def test_warming_short_span(self):
        eng = FlowPulse()
        bars = flat_bars()
        flows = [flow(-50), flow(-1)]                 # 数据跨度 49 秒 < 60
        eng.step(at(-30), flows, bars, [])
        self.assertEqual(eng.step(T0, flows, bars, []).state, WARMING)

    def test_warming_without_spot(self):
        eng = FlowPulse()
        flows, _ = self.strong_call_tape(0)
        eng.step(at(-30), flows, [], [])
        self.assertEqual(eng.step(T0, flows, [], []).state, WARMING)

    def test_tape_to_ignition_and_dedup(self):
        eng = FlowPulse()
        flows, bars = self.strong_call_tape(0)
        eng.step(at(-30), flows, bars, [])
        s = eng.step(T0, flows, bars, [])
        self.assertEqual(s.state, TREND_IGNITION, (s.lead_score, s.margin, s.aligned_gates, s.gates[CALL]))
        self.assertEqual(len(s.events), 1)
        ev = s.events[0]
        self.assertEqual((ev["state"], ev["direction"]), (TREND_IGNITION, CALL))
        # 滚动 5 分钟内再点火不重复发（12/22 用户定）
        for sec in (30, 270):
            flows2, bars2 = self.strong_call_tape(sec)
            s2 = eng.step(at(sec), flows2, bars2, [])
            self.assertEqual(s2.state, TREND_IGNITION)
            self.assertEqual(s2.events, [])
        # 满 5 分钟重新可发
        flows3, bars3 = self.strong_call_tape(300)
        s3 = eng.step(at(300), flows3, bars3, [])
        self.assertEqual(s3.state, TREND_IGNITION)
        self.assertEqual(len(s3.events), 1)
        self.assertEqual(len(eng.events), 2)

    def test_rolling_dedup_across_bucket_boundary(self):
        """12/22 13:04:30 和 13:05:00 连推两条：滚动去重不能再出现。"""
        eng = FlowPulse()
        n = []
        for sec in (240, 270, 300, 330, 540, 570, 600):      # 10:34:00 … 10:40:00
            flows, bars = self.strong_call_tape(sec)
            s = eng.step(at(sec), flows, bars, [])
            n += [sec] if s.events else []
        self.assertEqual(n, [270, 570])                      # 第一片是 WARMING

    def test_watch_produces_no_event(self):
        eng = FlowPulse()
        bars = flat_bars()
        flows = [flow(-5 - 20 * i, n=5, prem=30_000) for i in range(25)]
        eng.step(at(-30), flows, bars, [])
        s = eng.step(T0, flows, bars, [])
        self.assertNotIn(s.state, (TREND_IGNITION, REVERSAL_CONFIRMED))
        self.assertEqual(s.events, [])
        self.assertEqual(eng.events, [])


if __name__ == "__main__":
    unittest.main()
