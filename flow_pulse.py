"""
flow_pulse.py —— Flow Pulse 点火识别（新版，规则 v1.0，用户 2026-12-19 给定）
==========================================================================
规则原文：docs/FLOW_PULSE_IGNITION_RULES.md（用户上传的 flow-pulse-ignition-rules.md，原样保存）。
实现说明与规则没写死、由实现暂定的地方：docs/FLOW_PULSE_IMPLEMENTATION.md（"待确认"一节，等用户定）。

只做状态识别，不下单、不碰 B / S 交易逻辑（规则 §11.4：点火是状态识别，不是订单指令）。

用法（纯计算，单一标的；调用方负责按标的过滤 flow）：
    fp = FlowPulse(ticker="SPX", thresholds=SAMPLED)
    for t in 每 30 秒的时间片:
        snap = fp.step(t, flows, bars, gex)     # 只用 time <= t 的数据（内部再过滤一次）
        snap.state / snap.events

时间一律用带时区的 datetime（内部换成 epoch 秒算窗口；尾盘判断换成美东时间）。
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# 状态
WARMING = "WARMING"
NEUTRAL = "NEUTRAL"
TREND_WATCH = "TREND_WATCH"
TREND_IGNITION = "TREND_IGNITION"
REVERSAL_CONFIRMED = "REVERSAL_CONFIRMED"
EVENT_STATES = (TREND_IGNITION, REVERSAL_CONFIRMED)   # §10：只有这两种状态产生事件

CALL, PUT = "CALL", "PUT"
SIGN = {CALL: 1, PUT: -1}

GATE_FULL = {"G1": 30, "G2": 25, "G3": 25, "G4": 20}          # §4
GATE_CONFIRM = {"G1": 12, "G2": 10, "G3": 10, "G4": 8}        # §5：满分的 40%


@dataclass(frozen=True)
class Thresholds:
    """§9 两套阈值。"""
    g1_full: float      # G1 方向比例
    g2_full: float      # G2 5 分钟比例
    d3m_full: float     # G2 3 分钟变化
    inflect_min: float
    g3_full: float      # G3 区间比例
    g4_node: float      # G4 节点（§4.4：abs(ratio_60s) >= g4_node）


SAMPLED = Thresholds(g1_full=0.45, g2_full=0.25, d3m_full=0.25, inflect_min=0.10, g3_full=0.35, g4_node=0.15)
FULL_TAPE = Thresholds(g1_full=0.30, g2_full=0.17, d3m_full=0.17, inflect_min=0.07, g3_full=0.22, g4_node=0.10)


@dataclass(frozen=True)
class Params:
    """规则里的固定数字 + 规则没写死、实现暂定的参数（见 docs/FLOW_PULSE_IMPLEMENTATION.md「待确认」）。"""
    # —— 规则写死的 ——
    slice_s: int = 30
    fast_s: int = 60
    fast_band: float = 0.006
    atm_s: int = 300
    atm_band: float = 0.004
    prev_lo_s: int = 480
    prev_hi_s: int = 180
    band10_s: int = 600
    band10_band: float = 0.010
    bidask_s: int = 180
    sweep_s: int = 240
    price_s: int = 300
    band_count_min: int = 20
    close_hhmm: str = "16:00"       # 当天收盘（半日市 13:00；实盘由 flow_pulse_live 按 session_close_hhmm 传入）
    tail_minutes: int = 30          # 12/21 用户定：尾盘 = 收盘前 30 分钟（规则原文"15:00 ET 之后"，半日市不对）
    dedup_s: int = 300              # 12/22 用户定：滚动 5 分钟去重（规则原文是固定 5 分钟时段，跨界会连推两条）
    # —— 规则没写死、12/19 用户定的 ——
    near_node_pct: float = 0.0015   # "spot 靠近 GEX node"：|spot − node| ≤ max(spot × 0.15%, 一档行权价间距)（12/19 用户定）
    points_mode: str = "points"     # spot_move / bounce 按标的点数（规则数字 2.5 / 4 / 10 点看起来是 SPX 口径）


@dataclass(frozen=True)
class Flow:
    time: dt.datetime
    right: str            # "C" / "P"
    side: str             # 原始 side 文本（at_ask / above_ask / at_bid / below_mid …）
    strike: float
    premium_usd: float
    contracts: float
    has_sweep: bool = False
    contract: str = ""    # 合约代码（sweep 按合约去重用）


@dataclass(frozen=True)
class Bar:
    """1m K 线；time = 这根 bar 的开始时刻，bar 在 time + 60s 收完。"""
    time: dt.datetime
    close: float
    high: float
    low: float


@dataclass(frozen=True)
class GexSnap:
    time: dt.datetime
    net_gex: float
    nodes: tuple = ()        # 前三大 GEX node 价格
    strike_step: float = 0.0  # 这个标的现价附近的行权价间距（从 Heatmap 行权价网格读，见 strike_step()；0 = 不知道）


def strike_step(strikes, spot: float, band: float = 0.05) -> float:
    """现价 ±band 内相邻行权价间距的众数（相同时取较小的）；不够两档时用全部行权价；算不出返回 0。"""
    ks = sorted({float(k) for k in strikes if k is not None})
    near = [k for k in ks if spot > 0 and abs(k - spot) / spot <= band]
    for pool in (near, ks):
        diffs = [round(b - a, 6) for a, b in zip(pool, pool[1:]) if b - a > 1e-9]
        if diffs:
            cnt = {}
            for d in diffs:
                cnt[d] = cnt.get(d, 0) + 1
            return min(cnt, key=lambda d: (-cnt[d], d))
    return 0.0


def near_node_limit(spot: float, step: float, pct: float) -> float:
    """12/19 用户定："靠近节点"的距离上限 = max(现价 × pct, 一档行权价间距)。SPX 0.15% ≈ 9 点 > 5 点一档；
    $100 个股一档 $1 > $0.15。"""
    return max(spot * pct, step or 0.0)


# ---------------------------------------------------------------------------------------- 基础换算
def classify_side(side: str | None) -> str | None:
    """§2.1：buy / sell / None（无法识别）。
    先认精确的 above_mid / above_bid（buy）和 below_mid / below_ask（sell），再按包含 ask / bid 判断——
    否则 below_ask 会因为"包含 ask"被误判成 buy、above_bid 被误判成 sell。"""
    if not side:
        return None
    s = str(side).strip().lower()
    if s in ("above_mid", "above_bid"):
        return "buy"
    if s in ("below_mid", "below_ask"):
        return "sell"
    if "ask" in s:
        return "buy"
    if "bid" in s:
        return "sell"
    return None


def flow_direction(f: Flow) -> int:
    """§2.1：Call buy +1、Call sell −1、Put buy −1、Put sell +1；无法识别 0（不参与计算）。"""
    act = classify_side(f.side)
    r = str(f.right).upper()[:1]
    if act is None or r not in ("C", "P"):
        return 0
    return (1 if act == "buy" else -1) * (1 if r == "C" else -1)


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def rnd(x: float) -> int:
    """规则里的 round：四舍五入（.5 进位），不用 Python 的银行家舍入（round(2.5) = 2）。待确认。"""
    return int(math.floor(x + 0.5)) if x >= 0 else -int(math.floor(-x + 0.5))


def _ts(t: dt.datetime) -> float:
    if t.tzinfo is None:
        raise ValueError("时间必须带时区")
    return t.timestamp()


def _in_band(strike: float, spot: float, band: float) -> bool:
    return spot > 0 and abs(strike - spot) / spot <= band + 1e-12


# ---------------------------------------------------------------------------------------- 单个时间片的输入特征
@dataclass
class Features:
    t: dt.datetime
    spot: float = 0.0
    anchor_spot: float = 0.0
    spot_move: float = 0.0
    bounce_pts: float = 0.0          # max(上弹, 下弹)，只用来记录
    bounce_up: float = 0.0           # 现价 − 5 分钟最低（Call 方向用；12/21 用户定按方向分开）
    bounce_down: float = 0.0         # 5 分钟最高 − 现价（Put 方向用）
    fast_net_60s: float = 0.0
    fast_classified_60s: float = 0.0
    ratio_60s: float = 0.0
    contracts_60s: float = 0.0
    contracts_5m_avg_per_min: float = 0.0
    vol_accel: float = 0.0
    ratio_5m: float = 0.0
    ratio_5m_prev_3m: float = 0.0
    delta_3m: float = 0.0
    band_imb_10m: float = 0.0
    band_count_10m: int = 0          # 笔数（记录用）
    band_contracts_10m: float = 0.0  # 张数：G3 门槛 ≥ 20 张（12/21 用户定）
    call_buy_premium_3m: float = 0.0
    call_sell_premium_3m: float = 0.0
    put_buy_premium_3m: float = 0.0
    put_sell_premium_3m: float = 0.0
    call_sell_sweeps_3m: int = 0
    put_sell_sweeps_3m: int = 0
    sweeps_4m: dict = field(default_factory=lambda: {CALL: 0, PUT: 0})
    net_gex: float | None = None
    short_gamma: bool = False
    near_node: bool = False
    tail_session: bool = False


def _ratio(flows) -> float:
    """净 premium / 总 premium（只算能识别方向的 flow），夹在 [−1, 1]；没有 flow 时为 0。"""
    net = tot = 0.0
    for f, d in flows:
        net += d * f.premium_usd
        tot += f.premium_usd
    return clamp(net / tot, -1.0, 1.0) if tot > 0 else 0.0


def _dedup_sweeps(flows, direction: int, right: str | None = None, act: str | None = None) -> int:
    seen = set()
    for f, d in flows:
        if not f.has_sweep or d != direction:
            continue
        if right is not None and str(f.right).upper()[:1] != right:
            continue
        if act is not None and classify_side(f.side) != act:
            continue
        seen.add(f.contract or (f.right, f.strike))
    return len(seen)


def compute_features(t: dt.datetime, flows, bars, gex, p: Params = Params()) -> Features:
    """§3、§4 的原始量、§6 价格结构。只用 time <= t 的数据。"""
    T = _ts(t)
    ft = Features(t=t)
    et = t.astimezone(ET)
    ch, cm = (int(x) for x in p.close_hhmm.split(":"))
    close_et = et.replace(hour=ch, minute=cm, second=0, microsecond=0)
    ft.tail_session = et >= close_et - dt.timedelta(minutes=p.tail_minutes)

    # —— 价格（§6）：只用已经收完的 1m bar（开始时刻 + 60s ≤ t）——
    done = sorted((b for b in bars if _ts(b.time) + 60 <= T + 1e-9), key=lambda b: _ts(b.time))
    if done:
        ft.spot = done[-1].close
        # 12/22 用户定：足 5 分钟——起点 = 比现价那根早整 5 分钟的 bar 收盘价，反弹看其后的 5 根。
        # （之前取"开始 ≥ t − 300s 的第一根"的收盘价，整分钟只量 4 分钟、半分钟只量 3 分钟。）
        # 那根恰好缺失时用再早 1 分钟的；都没有（开盘不足 5 分钟，不能跨到昨天）退回窗口内第一根。
        want = _ts(done[-1].time) - p.price_s
        i = next((j for j in range(len(done) - 1, -1, -1) if want - 60 - 1e-9 <= _ts(done[j].time) <= want + 1e-9), None)
        if i is not None:
            anchor, win = done[i], done[i + 1:]
        else:
            win = [b for b in done if _ts(b.time) >= T - p.price_s - 1e-9]
            anchor = win[0] if win else None
        if anchor is not None:
            ft.anchor_spot = anchor.close
            ft.spot_move = ft.spot - ft.anchor_spot
            lo = min(b.low for b in win)
            hi = max(b.high for b in win)
            ft.bounce_up = max(ft.spot - lo, 0.0)
            ft.bounce_down = max(hi - ft.spot, 0.0)
            ft.bounce_pts = max(ft.bounce_up, ft.bounce_down)
        else:
            ft.anchor_spot = ft.spot

    # —— GEX（不晚于 t 的最新快照）——
    snaps = [g for g in gex if _ts(g.time) <= T + 1e-9]
    if snaps:
        g = max(snaps, key=lambda g: _ts(g.time))
        ft.net_gex = g.net_gex
        ft.short_gamma = g.net_gex < 0
        if ft.spot > 0:
            lim = near_node_limit(ft.spot, g.strike_step, p.near_node_pct)
            ft.near_node = any(abs(ft.spot - n) <= lim + 1e-9 for n in list(g.nodes)[:3])

    if ft.spot <= 0:
        return ft
    spot = ft.spot

    cls = [(f, flow_direction(f)) for f in flows if _ts(f.time) <= T + 1e-9]
    cls = [(f, d) for f, d in cls if d != 0]

    def window(lo_s, hi_s=0, band=None):
        lo, hi = T - lo_s, T - hi_s
        return [(f, d) for f, d in cls if lo < _ts(f.time) <= hi + 1e-9
                and (band is None or _in_band(f.strike, spot, band))]

    fast = window(p.fast_s, band=p.fast_band)
    ft.fast_net_60s = sum(d * f.premium_usd for f, d in fast)
    ft.fast_classified_60s = sum(f.premium_usd for f, _ in fast)
    ft.ratio_60s = clamp(ft.fast_net_60s / ft.fast_classified_60s, -1, 1) if ft.fast_classified_60s > 0 else 0.0
    ft.contracts_60s = sum(f.contracts for f, _ in fast)
    five_fast = window(p.atm_s, band=p.fast_band)
    ft.contracts_5m_avg_per_min = sum(f.contracts for f, _ in five_fast) / (p.atm_s / 60)
    ft.vol_accel = ft.contracts_60s / ft.contracts_5m_avg_per_min if ft.contracts_5m_avg_per_min > 0 else 0.0

    ft.ratio_5m = _ratio(window(p.atm_s, band=p.atm_band))
    ft.ratio_5m_prev_3m = _ratio(window(p.prev_lo_s, p.prev_hi_s, band=p.atm_band))
    ft.delta_3m = ft.ratio_5m - ft.ratio_5m_prev_3m

    band10 = window(p.band10_s, band=p.band10_band)
    ft.band_count_10m = len(band10)
    tot = sum(f.contracts for f, _ in band10)
    ft.band_contracts_10m = tot
    bull = sum(f.contracts for f, d in band10 if d > 0)
    bear = sum(f.contracts for f, d in band10 if d < 0)
    ft.band_imb_10m = (bull - bear) / tot if tot > 0 else 0.0

    ba = window(p.bidask_s)
    for f, d in ba:
        r = str(f.right).upper()[:1]
        act = classify_side(f.side)
        key = ("call" if r == "C" else "put") + "_" + act + "_premium_3m"
        setattr(ft, key, getattr(ft, key) + f.premium_usd)
    ft.call_sell_sweeps_3m = _dedup_sweeps(ba, -1, right="C", act="sell")
    ft.put_sell_sweeps_3m = _dedup_sweeps(ba, +1, right="P", act="sell")

    sw = window(p.sweep_s)
    ft.sweeps_4m = {CALL: _dedup_sweeps(sw, +1), PUT: _dedup_sweeps(sw, -1)}
    return ft


# ---------------------------------------------------------------------------------------- 四道 gate
def bid_confirms(ft: Features) -> dict:
    """§4.4 Bid/Ask 确认。返回 {CALL: bull_bid_safe, PUT: bear_bid_ask_confirm} 以及中间量。
    call_bid_confirm（Call 卖盘重）是看跌证据 → 给 Put 方向；put_bid_confirm（Put 卖盘重）是看涨证据 → 给 Call 方向。"""
    # 12/21 用户定（与 dannycyf9 的 spx_flow_pulse 一致）：卖盘 > 1.2 × 买盘 是必要条件，再满足
    #（差额 ≥ $120,000 或 卖方 sweep ≥ 2 或 现价靠近 GEX 节点）之一。之前读成"(比例 且 差额) 或 sweep 或 靠近节点"，
    # 现价靠近节点时 bid 确认自动成立，太宽。
    call_bid_confirm = (ft.call_sell_premium_3m > 1.2 * ft.call_buy_premium_3m
                        and (ft.call_sell_premium_3m - ft.call_buy_premium_3m >= 120_000
                             or ft.call_sell_sweeps_3m >= 2 or ft.near_node))
    bear_bid_ask_confirm = call_bid_confirm and (ft.put_buy_premium_3m > 0 or ft.fast_net_60s < 0)
    put_bid_confirm = (ft.put_sell_premium_3m > 1.2 * ft.put_buy_premium_3m
                       and (ft.put_sell_premium_3m - ft.put_buy_premium_3m >= 120_000
                            or ft.put_sell_sweeps_3m >= 2 or ft.near_node))
    bull_bid_safe = (put_bid_confirm and ft.call_buy_premium_3m > 0 and ft.fast_net_60s > 0
                     and (not ft.short_gamma or ft.bounce_up >= 1.5))
    return {CALL: bull_bid_safe, PUT: bear_bid_ask_confirm,
            "call_bid_confirm": call_bid_confirm, "put_bid_confirm": put_bid_confirm}


BID_BONUS = {CALL: 6, PUT: 7}   # 12/19 用户定：Call 方向（bull_bid_safe 成立）+6，Put 方向（bear_bid_ask_confirm 成立）+7


def gate_scores(ft: Features, side: str, th: Thresholds) -> dict:
    sign = SIGN[side]
    # 12/21 用户定（与 dannycyf9 的 spx_flow_pulse 一致）：60 秒净资金流与本方向同向（净额和比例都 > 0）才计 G1；
    # 金额分、成交量加速分只给同向一边（之前按 abs 两边都拿，会把对面分数抬高、点火偏少）。
    fast_with = ft.fast_net_60s * sign > 0
    # G1
    aligned = max(ft.ratio_60s * sign, 0.0)
    if fast_with and aligned > 0:
        base = rnd(clamp(aligned / th.g1_full * 16, 0, 16))
        a = ft.fast_net_60s * sign
        amount = 8 if a >= 150_000 else 5 if a >= 60_000 else 3 if a >= 20_000 else 1
        v = ft.vol_accel
        accel = 6 if v >= 1.5 else 4 if v >= 1.15 else 2 if v >= 0.9 else 0
    else:
        base = amount = accel = 0
    g1 = min(30, base + amount + accel)
    # G2
    cap = 5 if ft.tail_session else 11
    static_part = rnd(clamp(max(ft.ratio_5m * sign, 0) / th.g2_full * cap, 0, cap))
    delta_part = rnd(clamp(max(ft.delta_3m * sign, 0) / th.d3m_full * 14, 0, 14))
    g2 = min(25, static_part + delta_part)
    # G3
    g3 = 0 if ft.band_contracts_10m < 20 else rnd(clamp(max(ft.band_imb_10m * sign, 0) / th.g3_full * 25, 0, 25))
    # G4
    n = ft.sweeps_4m[side]
    sweep = 10 if n >= 3 else 7 if n == 2 else 3 if n == 1 else 0
    # 12/21 用户定：bid 加分、负 gamma +5、靠近节点 +5 也只给 60 秒净资金流同向的一边（sweep 分各算各的）
    bid = BID_BONUS[side] if (fast_with and bid_confirms(ft)[side]) else 0
    gamma = 5 if (fast_with and ft.short_gamma) else 0
    node = 5 if (fast_with and ft.near_node and abs(ft.ratio_60s) >= th.g4_node) else 0
    g4 = min(20, sweep + bid + gamma + node)
    return {"G1": g1, "G2": g2, "G3": g3, "G4": g4,
            "detail": {"g1_base": base, "g1_amount": amount, "g1_accel": accel, "g2_static": static_part,
                       "g2_delta": delta_part, "g4_sweep": sweep, "g4_bid": bid, "g4_gamma": gamma, "g4_node": node}}


# ---------------------------------------------------------------------------------------- 状态判定
@dataclass
class Snapshot:
    t: dt.datetime
    state: str
    lead_side: str | None = None
    lead_score: int = 0
    opp_score: int = 0
    margin: int = 0
    aligned_gates: int = 0
    gates: dict = field(default_factory=dict)        # {CALL: {...}, PUT: {...}}
    flags: dict = field(default_factory=dict)
    features: Features | None = None
    events: list = field(default_factory=list)


def classify(ft: Features, th: Thresholds = SAMPLED) -> Snapshot:
    """§5–§8：给定特征，判定状态（不含 WARMING 与事件去重，那两样在 FlowPulse.step 里）。"""
    g = {CALL: gate_scores(ft, CALL, th), PUT: gate_scores(ft, PUT, th)}
    tot = {s: sum(g[s][k] for k in GATE_FULL) for s in (CALL, PUT)}
    lead = CALL if tot[CALL] >= tot[PUT] else PUT
    opp = PUT if lead == CALL else CALL
    sign = SIGN[lead]
    lead_score, opp_score = tot[lead], tot[opp]
    margin = lead_score - opp_score
    aligned_gates = sum(1 for k in GATE_FULL if g[lead][k] >= GATE_CONFIRM[k] and g[lead][k] > g[opp][k])

    counter_trend = (lead == CALL and ft.spot_move <= -4.0) or (lead == PUT and ft.spot_move >= 4.0)
    trend_aligned = (lead == CALL and ft.spot_move >= 2.5) or (lead == PUT and ft.spot_move <= -2.5)
    inflecting = ft.delta_3m * sign >= th.inflect_min - 1e-12   # delta_3m = ratio_5m − ratio_5m_prev_3m
    fast_agrees = ft.fast_net_60s * sign > 0 and g[lead]["G1"] >= 12
    lead_sweeps = ft.sweeps_4m[lead]
    overextended_call_chase = lead == CALL and (
        ft.spot_move >= 10.0 or (ft.spot_move >= 9.0 and (not ft.short_gamma or ft.tail_session)))
    put_breakdown_ok = lead != PUT or ft.short_gamma or ft.spot_move <= -6.0
    gamma_accel = ft.short_gamma and ft.vol_accel >= 1.15 and lead_sweeps >= 2
    price_ok = trend_aligned or gamma_accel

    ignition = (not counter_trend and lead_score >= 65 and margin >= 20 and aligned_gates >= 3
                and not overextended_call_chase and put_breakdown_ok and price_ok)

    reversal = False
    fresh_reversal = fast_rev_confirmed = False
    fast_rev_lead = lead_score - g[lead]["G3"]      # 待确认：fast_rev_lead 规则没定义，暂按"去掉 G3 的总分"
    fast_rev_opp = opp_score - g[opp]["G3"]
    if counter_trend:
        fresh_reversal = (g[opp]["G3"] > g[lead]["G3"] or g[lead]["G3"] <= 8 or abs(ft.delta_3m) >= 0.40)
        lead_confirm = bid_confirms(ft)[lead] or lead_sweeps >= 1 or ft.near_node
        fast_rev_confirmed = (g[opp]["G3"] > g[lead]["G3"] and fast_rev_lead >= 46
                              and fast_rev_lead >= fast_rev_opp + 16 and g[lead]["G1"] >= 18 and lead_confirm)
        bounce_lead = ft.bounce_up if lead == CALL else ft.bounce_down     # 12/21 用户定：按领先方向取上弹 / 下弹
        if fast_agrees and inflecting and bounce_lead >= 1.5 and fresh_reversal:
            reversal = (lead_score >= 60 and margin >= 18) or fast_rev_confirmed

    watch = lead_score >= 50 and margin >= 14 and aligned_gates >= 2
    state = REVERSAL_CONFIRMED if reversal else TREND_IGNITION if ignition else TREND_WATCH if watch else NEUTRAL
    flags = dict(counter_trend=counter_trend, trend_aligned=trend_aligned, inflecting=inflecting,
                 fast_agrees=fast_agrees, lead_sweeps=lead_sweeps, overextended_call_chase=overextended_call_chase,
                 put_breakdown_ok=put_breakdown_ok, gamma_accel=gamma_accel, price_ok=price_ok,
                 fresh_reversal=fresh_reversal, fast_rev_lead=fast_rev_lead, fast_rev_opp=fast_rev_opp,
                 fast_rev_confirmed=fast_rev_confirmed)
    return Snapshot(t=ft.t, state=state, lead_side=lead, lead_score=lead_score, opp_score=opp_score, margin=margin,
                    aligned_gates=aligned_gates, gates=g, flags=flags, features=ft)


# ---------------------------------------------------------------------------------------- 逐时间片运行 + 事件去重
class FlowPulse:
    """按 30 秒时间片逐个调用 step()。WARMING（§3）与事件去重（§10）在这里。"""

    def __init__(self, ticker: str = "SPX", thresholds: Thresholds = SAMPLED, params: Params = Params()):
        self.ticker = ticker
        self.th = thresholds
        self.p = params
        self.generations = 0
        self._emitted: dict = {}        # (状态, 方向) → 上次产生事件的时刻（epoch 秒）
        self.events: list = []

    def step(self, t: dt.datetime, flows, bars, gex) -> Snapshot:
        T = _ts(t)
        self.generations += 1
        ft = compute_features(t, flows, bars, gex, self.p)
        times = [_ts(f.time) for f in flows if _ts(f.time) <= T + 1e-9 and flow_direction(f) != 0]
        span = (max(times) - min(times)) if times else 0.0
        if self.generations < 2 or span < 60 or ft.spot <= 0:
            return Snapshot(t=t, state=WARMING, features=ft)
        snap = classify(ft, self.th)
        if snap.state in EVENT_STATES:
            key = (snap.state, snap.lead_side)
            last = self._emitted.get(key)
            if last is None or T - last >= self.p.dedup_s - 1e-6:      # 距上一条同状态、同方向的事件满 5 分钟才再发
                self._emitted[key] = T
                ev = {"ticker": self.ticker, "time": t.isoformat(), "state": snap.state,
                      "direction": snap.lead_side, "lead_score": snap.lead_score, "opp_score": snap.opp_score,
                      "margin": snap.margin, "aligned_gates": snap.aligned_gates, "spot": ft.spot,
                      "spot_move": round(ft.spot_move, 2),
                      "gates": {s: {k: snap.gates[s][k] for k in GATE_FULL} for s in (CALL, PUT)}}
                snap.events.append(ev)
                self.events.append(ev)
        return snap
