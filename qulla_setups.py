"""
qulla_setups.py —— Qullamaggie（Kristjan Kullamägi）三种形态的日线识别（纯函数，不联网，零第三方依赖）
====================================================================================================
规则来源：他本人的文章《3 TIMELESS setups that have made me TENS OF MILLIONS!》（2021-01-08，用户提供的 PDF）。
每个参数都标了出处，三类不要混：
    [原文] 文章里写明的数字 / 条件
    [校准] 文章只有定性描述（"有序回调""区间收窄"），数字按他文中的示例图反推：
           突破 TSLA 2020-06-01、MNKD 2013-05-10、AAXN(AXON) 2004-01-09
           EP   NVDA 2016-11-11、NVDA 2017-05-10、FSLR 2007-11-08（反例：NVDA 2017-02-10 "This is not an EP"）
           抛物线 AIG 2009-08、GBTC 2017-12
    [自定] 文章没写、图上也看不出来，本项目自己定的工程参数，随时可改
与日内 GEX 实盘（baseline.py 等）无关：这里只选股，不开仓。

一根日线 = Bar(date=20261228, o, h, l, c, v)；bars 一律按日期升序。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import NamedTuple


class Bar(NamedTuple):
    date: int
    o: float
    h: float
    l: float
    c: float
    v: float


@dataclass(frozen=True)
class Params:
    # ---- 通用
    adr_len: int = 20                   # [第三方转述他的 FAQ] ADR% = 20 日平均(最高 / 最低 − 1)
    pinned_range: float = 0.015         # [自定] 最近 5 天平均振幅 < 1.5% 而 ADR 还很高 = 被收购、价格钉死
    # ---- 突破
    bo_min_move: float = 0.30           # [原文] 之前 1–3 个月内有过 30–100%+ 的大涨
    bo_move_bars: int = 40              # [校准] 大涨"持续几天到几周"：在平台起点之前这么多根里找最低点
    bo_base_min: int = 10               # [原文] 整理 2 周 ~ 2 个月
    bo_base_max: int = 42               # [原文] 同上（2 个月 ≈ 42 个交易日）
    bo_early_min: int = 5               # [自定] 5–9 天的平台算"还在构筑"，只放观察
    bo_max_depth_adr: float = 4.5       # [校准] 回调深度 ≤ 4.5 × ADR（三张示例图 2.5–3.7 倍）
    bo_max_depth: float = 0.35          # [自定] 且不超过 35%
    bo_max_retrace: float = 0.50        # [自定] 且回吐不超过之前涨幅的一半
    bo_tight_bars: int = 10             # [校准] 突破位 = 最近 10 天最高价（示例图都是突破收窄区上沿，不是前高）
    bo_max_tight: float = 0.85          # [校准] 区间收窄：最近 10 天振幅 ≤ 整个平台深度的 85%
    bo_ma_slack_adr: float = 0.75       # [校准] "沿 10/20 日线走"：收盘不低于 20 日线 0.75 × ADR 以上
    bo_max_ext_adr: float = 1.5         # [自定] 收盘高出 10 日线超过 1.5 × ADR = 已经走远，不算在平台里
    bo_near_adr: float = 1.0            # [自定] 离突破位 ≤ 1 × ADR 才算"临近触发"
    bo_fresh: int = 2                   # [自定] 突破后 2 天内仍列出（含当天共 3 天）
    bo_min_adr: float = 0.04            # [自定] "fast moving stocks"；原文没给数字，第三方整理多为 4–5%
    # 窄区突破位（用户 2026-12-30 定：形态合格的，如果近 3 天很窄而且缩量，另加一个更低的突破位；原突破位不变，两种分开统计）
    bo_narrow_bars: int = 3             # [用户] 近 3 天
    bo_narrow_adr: float = 1.0          # [自定] "很窄" = 3 天总振幅 ≤ 1 × ADR
    bo_narrow_vol: float = 0.80         # [自定] "缩量" = 3 天均量 ≤ 50 日均量的 80%
    bo_vol_up: float = 1.5              # [自定] 突破时量比 ≥ 1.5 写"放量"，< 1 写"没放量"；只标注和分开统计，不当门槛
    max_stop_adr: float = 1.0           # [原文] 止损（当日低点）不能宽于 1 × ADR / ATR，否则不做
    # ---- EP
    ep_min_gap: float = 0.10            # [原文] 跳空 10%+
    ep_min_vol: float = 3.0             # [校准] 当日成交量 ≥ 3 × 20 日均量（NVDA 6.0 / 5.2 倍，FSLR 3.7 倍）
    ep_lookback: int = 5                # [自定] 最近 5 个交易日内发生的 EP 都列出来
    ep_min_range: float = 0.02          # [自定] 当天振幅 < 2% 多半是被收购，价格钉死，排除
    ep_quiet_rally: float = 0.20        # [校准] 之前 3 个月涨幅 ≤ 20% 记为"之前没涨过"。原文是"最好"不是必须；
                                        #        他称为"横盘 4 个月"的 NVDA 2017-05：前 3 个月 −13%、前 6 个月 +53%，所以只看 3 个月
    # ---- 抛物线
    pa_large_cap: float = 2e9           # [自定] 原文只说 larger / smaller cap，没给分界
    pa_gain_large: float = 0.50         # [原文] 大市值几天到几周涨 50–100%+
    pa_gain_small: float = 3.00         # [原文] 小市值 300–1000%+
    pa_window: int = 15                 # [自定] "几天到几周" = 15 个交易日
    pa_min_streak: int = 3              # [原文] 连涨 3–5 天以上
    pa_fresh: int = 2                   # [自定] 连涨结束后 2 天内仍列出（刚出现裂缝）
    pa_min_ext_adr: float = 1.5         # [校准] 离 10 日线（目标位）至少 1.5 × ADR 才有空间（AIG 8/31 刚好 1.6 倍）
    pa_long_drop: float = 0.45          # [校准] 原文"几天内跌 50–60%+"；GBTC 进场前一晚（12/21）是 −49.9%，留一点余量
    pa_long_max_bounce: float = 0.50    # [自定] 已经从低点反弹超过 50%（原文说能弹 50–100%）就不再列
    pa_long_window: int = 7             # [自定] "几天内"


P = Params()


@dataclass
class Hit:
    setup: str                          # breakout / ep / parabolic_short / parabolic_long
    status: str                         # 见各 detect_*
    score: float                        # 0–100，只用于同一形态内排序，不是胜率
    date: int                           # 数据截止日（最后一根日线）
    metrics: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)


# ------------------------------------------------------------------------------------------- 指标
def sma(vals: list[float], n: int, end: int | None = None) -> float | None:
    """vals[:end] 的最后 n 个的平均；不够长返回 None。"""
    end = len(vals) if end is None else end
    return sum(vals[end - n:end]) / n if end >= n else None


def adr(bars: list[Bar], n: int = P.adr_len) -> float | None:
    if len(bars) < n:
        return None
    return sum(b.h / b.l - 1 for b in bars[-n:]) / n


def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


# ------------------------------------------------------------------------------------------- 突破
def find_base(bars: list[Bar], p: Params = P) -> tuple[dict | None, str]:
    """以最后一根为止，是不是一个合格的整理平台。返回 (平台数据, "") 或 (None, 不合格原因)。"""
    if len(bars) < p.bo_base_max + p.bo_early_min + 20:
        return None, "历史不足"
    a = adr(bars, p.adr_len)
    if a < p.bo_min_adr:
        return None, "ADR 太低"
    if adr(bars, 5) < p.pinned_range:
        return None, "价格钉死，疑似被收购"
    n = len(bars)
    win0 = n - p.bo_base_max - 1
    top = max(b.h for b in bars[win0:])
    # 平台起点：窗口里第一根碰到最高价（容差半个 ADR）的 K 线；平顶通道里后面略创新高不会把平台"重置"
    start = next(i for i in range(win0, n) if bars[i].h >= top * (1 - 0.5 * a))
    length = n - 1 - start
    if length < p.bo_early_min:
        return None, "还在创新高，没有平台"
    if start == win0:
        return None, "平台超过 2 个月"
    before = bars[max(0, start - p.bo_move_bars):start + 1]
    move_low = min(b.l for b in before)
    move = bars[start].h / move_low - 1
    if move < p.bo_min_move:
        return None, "之前没有 30% 以上的大涨"
    base = bars[start + 1:]
    low = min(b.l for b in base)
    depth = 1 - low / top
    a_ref = max(a, adr(bars[:start + 1], p.adr_len) or 0)   # 平台越收窄 ADR 越小；用现在的 ADR 量深度会误杀好平台（TSLA 2020）
    if depth > min(p.bo_max_depth, p.bo_max_depth_adr * a_ref):
        return None, "回调太深"
    if (top - low) > p.bo_max_retrace * (top - move_low):
        return None, "回吐超过涨幅一半"
    half = len(base) // 2
    low1, low2 = min(b.l for b in base[:half]), min(b.l for b in base[half:])
    if low2 <= low1:
        return None, "没有更高的低点"
    tight = base[-p.bo_tight_bars:]
    pivot, tight_low = max(b.h for b in tight), min(b.l for b in tight)
    tight_rng = 1 - tight_low / pivot
    if len(base) > p.bo_tight_bars and tight_rng > p.bo_max_tight * depth:
        return None, "区间没有收窄"
    closes = [b.c for b in bars]
    s10, s20, s50 = sma(closes, 10), sma(closes, 20), sma(closes, 50)
    s20p, s50p = sma(closes, 20, n - 5), sma(closes, 50, n - 5)
    c = closes[-1]
    if s50 is None or s50p is None or s50 <= s50p:
        return None, "50 日线没有上行"
    if c < s20 * (1 - p.bo_ma_slack_adr * a):
        return None, "跌破 20 日线太多"
    if c > s10 * (1 + p.bo_max_ext_adr * a):
        return None, "离 10 日线太远"
    vols = [b.v for b in bars]
    v50, v5 = sma(vols, 50), sma(vols, 5)
    return {"adr": a, "move": move, "base_len": length, "depth": depth, "tight": tight_rng, "pivot": pivot,
            "base_low": low, "base_top": top, "base_start": bars[start].date,
            "sma10": s10, "sma20": s20, "sma50": s50, "ma20_rising": s20 > s20p,
            "dry_up": v5 / v50 if v50 else 1.0, "dist": pivot / c - 1}, ""


def narrow_pivot(bars: list[Bar], pivot: float, a: float, p: Params = P) -> dict:
    """平台右端又窄又缩量的那几天的最高价；不合格、或者不比原突破位低，返回空。"""
    w = bars[-p.bo_narrow_bars:]
    hi, lo, v50 = max(b.h for b in w), min(b.l for b in w), sma([b.v for b in bars], 50)
    dry = sum(b.v for b in w) / len(w) / v50 if v50 else 1.0
    if hi >= pivot or 1 - lo / hi > p.bo_narrow_adr * a or dry > p.bo_narrow_vol:
        return {}
    return {"narrow": hi, "narrow_rng": 1 - lo / hi, "narrow_vol": dry}


# [校准] 平时到这一分钟成交了全天的多少（开盘后分钟数 → 占比）：2026-12-22 至 12-29 领涨股 52 只 × 4 个完整交易日的 5 分钟线平均。
# 个股差别不小（9:50 那格四分位 3%–8%），所以盘中量比只是估计，越早越粗。
DAY_CURVE = ((0, 0.0), (5, 0.026), (10, 0.037), (20, 0.063), (30, 0.083), (45, 0.117), (65, 0.158), (90, 0.205), (120, 0.256), (150, 0.301), (210, 0.390), (270, 0.482), (315, 0.555), (355, 0.629), (375, 0.691), (385, 0.748), (390, 1.000))


def day_share(minute: float) -> float | None:
    """开盘后 minute 分钟，平时已经成交了全天的多少。只适用于 390 分钟的正常交易日。"""
    for (a, x), (b, y) in zip(DAY_CURVE, DAY_CURVE[1:]):
        if a < minute <= b:
            return x + (y - x) * (minute - a) / (b - a)
    return None


def volume_text(ratio: float, p: Params = P) -> str:
    return f"放量 {ratio:.1f} 倍" if ratio >= p.bo_vol_up else f"没放量（{ratio:.1f} 倍）" if ratio < 1 else f"量 {ratio:.1f} 倍"


def _base_score(b: dict) -> float:
    """平台质量 0–100：之前涨幅、收窄、均线、缩量、离突破位、波动率。"""
    s = 25 * _clip((b["move"] - 0.30) / 0.70)
    s += 25 * _clip((1 - b["tight"] / b["depth"]) / 0.6)
    s += 15 * (1.0 if b["ma20_rising"] and b["sma10"] >= b["sma20"] else 0.5 if b["ma20_rising"] else 0.0)
    s += 10 * _clip((1.1 - b["dry_up"]) / 0.6)
    s += 15 * _clip(1 - max(b["dist"], 0) / b["adr"])
    s += 10 * _clip((b["adr"] - 0.04) / 0.04)
    return round(s, 1)


def detect_breakout(bars: list[Bar], p: Params = P) -> tuple[Hit | None, str]:
    """status：triggered 最近几天内突破且守住 / ready 临近触发 / building 平台还在构筑（或离突破位还远）。"""
    n = len(bars)
    if n < 2 + p.bo_fresh:
        return None, "历史不足"
    c = bars[-1].c
    for ago in range(p.bo_fresh, -1, -1):                   # 从早到晚找第一次突破：TSLA 5/29 刚摸过线、6/1 才放量走开
        i = n - 1 - ago
        t, prev = bars[i], find_base(bars[:i], p)[0]        # 平台只用突破日之前的数据，不偷看
        if not (prev and prev["base_len"] >= p.bo_base_min and t.c > prev["pivot"] and t.c > bars[i - 1].c):
            continue
        if any(b.c < prev["pivot"] for b in bars[i + 1:]):  # 又跌回平台里：不算守住
            continue
        a, buy = prev["adr"], max(prev["pivot"], t.o)       # 在突破位（跳空则开盘价）买、止损当日低点
        m = {**prev, "close": c, "trigger_date": t.date, "days_ago": ago, "stop": t.l, "stop_width": 1 - t.l / buy,
             "day_chg": t.c / bars[i - 1].c - 1, "ext_adr": (c / prev["pivot"] - 1) / a, "dist": 0.0,
             "rvol": t.v / (sum(b.v for b in bars[i - 20:i]) / 20)}
        notes = [f"突破日{volume_text(m['rvol'], p)}"]
        if m["stop_width"] > p.max_stop_adr * a:
            notes.append("突破日低点离买点超过 1×ADR，按原文规则不做")
        if m["ext_adr"] > 1:
            notes.append("现价已离突破位超过 1×ADR，现在追就晚了，等下一个平台")
        return Hit("breakout", "triggered", _base_score(prev), bars[-1].date, m, notes), ""
    cur, why = find_base(bars, p)
    if not cur:
        return None, why
    near = cur["dist"] <= p.bo_near_adr * cur["adr"]
    status = "ready" if near and cur["base_len"] >= p.bo_base_min else "building"
    notes = []
    if cur["base_len"] < p.bo_base_min:
        notes.append(f"平台才 {cur['base_len']} 天，原文要 2 周以上")
    if not cur["ma20_rising"]:
        notes.append("20 日线走平，不如上行的好")
    if nar := narrow_pivot(bars, cur["pivot"], cur["adr"], p):
        notes.append(f"窄区突破位 {nar['narrow']:.2f}（近 {p.bo_narrow_bars} 天振幅 {nar['narrow_rng']:.1%}，量是 50 日均量的 {nar['narrow_vol']:.0%}）")
    return Hit("breakout", status, _base_score(cur), bars[-1].date, {**cur, "close": c, **nar}, notes), ""


# ------------------------------------------------------------------------------------------- EP
def detect_ep(bars: list[Bar], p: Params = P, eps_growth: float | None = None,
              rev_growth: float | None = None) -> tuple[Hit | None, str]:
    """最近 ep_lookback 天里最近的一次 EP。status：new 今天 / holding 之后一直守住 EP 当天低点。"""
    n = len(bars)
    why = "近期没有 10% 以上的跳空"
    for i in range(n - 1, max(n - 1 - p.ep_lookback, 21), -1):
        b, pc = bars[i], bars[i - 1].c
        gap = b.o / pc - 1
        if gap < p.ep_min_gap:
            continue
        v20 = sum(x.v for x in bars[i - 20:i]) / 20
        rvol = b.v / v20 if v20 else 0.0
        if rvol < p.ep_min_vol:
            why = f"跳空了但量不够（{rvol:.1f} 倍）"
            continue
        if b.h / b.l - 1 < p.ep_min_range:
            why = "跳空后价格钉死，疑似被收购"
            continue
        if b.c < b.o and b.c < (b.h + b.l) / 2:              # NVDA 2017-02-10：gapped up but sold off
            why = "跳空后被卖下来"
            continue
        if any(x.c < b.l for x in bars[i + 1:]):
            why = "之后收盘跌破 EP 当天低点"
            continue
        r63 = pc / bars[i - 64].c - 1 if i >= 64 else None
        r126 = pc / bars[i - 127].c - 1 if i >= 127 else None
        quiet = r63 is not None and r63 <= p.ep_quiet_rally
        a = adr(bars[:i], p.adr_len)
        grow = [g for g in (eps_growth, rev_growth) if g is not None]
        s = 30 * _clip((rvol - 2) / 6) + 20 * _clip((gap - 0.05) / 0.20) + (20 if quiet else 0)
        s += 15 * _clip((b.c - b.l) / (b.h - b.l))
        s += 15 * (sum(_clip(g / 1.0) for g in grow) / len(grow) if grow else 0)
        m = {"ep_date": b.date, "gap": gap, "rvol": rvol, "prior_3m": r63, "prior_6m": r126, "quiet": quiet,
             "adr": a, "stop": b.l, "close": bars[-1].c, "since": bars[-1].c / b.c - 1, "days_ago": n - 1 - i,
             "ep_high": b.h, "stop_width": 1 - b.l / bars[-1].c, "eps_growth": eps_growth, "rev_growth": rev_growth}
        notes = [] if quiet else ["之前 3 个月已经涨过一段，惊喜程度打折"]
        notes.append("催化剂要自己核实：财报 / 指引 / 批文 / 政策")
        return Hit("ep", "new" if i == n - 1 else "holding", round(s, 1), bars[-1].date, m, notes), ""
    return None, why


# ------------------------------------------------------------------------------------------- 抛物线
def _parabolic_run(bars: list[Bar], top: int, mktcap: float | None, p: Params) -> tuple[float, float, int]:
    """到 top 这根为止：(15 日内最低 → 最高的涨幅, 要求的涨幅, 截止 top 的连涨天数)。"""
    lo = min(b.l for b in bars[max(0, top - p.pa_window + 1):top + 1])
    need = p.pa_gain_large if (mktcap or 0) >= p.pa_large_cap else p.pa_gain_small
    k, i = 0, top
    while i > 0 and bars[i].c > bars[i - 1].c:
        k, i = k + 1, i - 1
    return bars[top].h / lo - 1, need, k


def detect_parabolic_short(bars: list[Bar], mktcap: float | None = None, p: Params = P) -> tuple[Hit | None, str]:
    """status：running 还在连涨（等，不要抢跑）/ cracked 连涨刚断（出现裂缝）。"""
    n = len(bars)
    if n < 40:
        return None, "历史不足"
    for ago in range(0, p.pa_fresh + 1):
        top = n - 1 - ago
        gain, need, streak = _parabolic_run(bars, top, mktcap, p)
        if ago and bars[top + 1].c >= bars[top].c:            # top 之后必须是下跌日，否则连涨没断
            continue
        if gain < need:
            why = f"15 日涨幅 {gain:.0%}，不到要求的 {need:.0%}"
            continue
        if bars[top].h < 0.95 * max(b.h for b in bars[max(0, top - p.pa_window + 1):top + 1]):
            why = "已经崩过一轮，这是反弹不是冲顶"
            continue
        if streak < p.pa_min_streak:
            why = f"连涨 {streak} 天，不到 3 天"
            continue
        closes = [b.c for b in bars]
        s10, s20 = sma(closes, 10), sma(closes, 20)
        c, a = closes[-1], adr(bars[:top + 1], p.adr_len)
        if c / s10 - 1 < p.pa_min_ext_adr * a:
            return None, "离 10 日线（目标位）太近，没有空间"
        s = 40 * _clip((gain / need - 1) / 1.5) + 25 * _clip((streak - 2) / 4) + 35 * _clip((c / s10 - 1) / (4 * a))
        m = {"gain": gain, "need": need, "streak": streak, "close": c, "sma10": s10, "sma20": s20,
             "target_10": s10 / c - 1, "target_20": s20 / c - 1, "stop": bars[-1].h, "adr": a, "days_ago": ago}
        return Hit("parabolic_short", "cracked" if ago else "running", round(s, 1), bars[-1].date, m,
                   ["原文：风险最大的形态；等跌破开盘区间低点或 VWAP 反抽失败，不要抢跑"]), ""
    return None, why


def detect_parabolic_long(bars: list[Bar], mktcap: float | None = None, p: Params = P) -> tuple[Hit | None, str]:
    """抛物线见顶后几天内腰斩 → 反弹候选。status：watch。"""
    n = len(bars)
    if n < 40:
        return None, "历史不足"
    w = range(n - 1 - p.pa_long_window, n)
    top = max(w, key=lambda i: bars[i].h)
    if top == n - 1:
        return None, "今天就是高点"
    gain, need, _ = _parabolic_run(bars, top, mktcap, p)
    low = min(b.l for b in bars[top + 1:])
    drop = 1 - low / bars[top].h
    if gain < need:
        return None, "见顶前不是抛物线"
    if drop < p.pa_long_drop:
        return None, f"从高点只跌了 {drop:.0%}"
    c = bars[-1].c
    if c / low - 1 > p.pa_long_max_bounce:
        return None, "已经从低点反弹超过 50%"
    s = 60 * _clip((drop - 0.4) / 0.3) + 40 * _clip(1 - (c / low - 1) / 0.5)
    return Hit("parabolic_long", "watch", round(s, 1), bars[-1].date,
               {"gain": gain, "drop": drop, "close": c, "low": low, "bounce": c / low - 1, "stop": bars[-1].l,
                "days_since_top": n - 1 - top, "top": bars[top].h},
               ["原文：少见；开盘区间高点或第一根 5 分钟阳线进"]), ""


# ------------------------------------------------------------------------------------------- 大盘
def market_regime(bars: list[Bar]) -> dict:
    """10 日线在 20 日线上方且都上行 = 可以做多（来源：Schwager 新书第 1 章的第三方摘要，不在本文章里）。"""
    cl = [b.c for b in bars]
    n = len(cl)
    s10, s20, p10, p20 = sma(cl, 10), sma(cl, 20), sma(cl, 10, n - 1), sma(cl, 20, n - 1)
    above, rising = s10 > s20, s10 > p10 and s20 > p20
    return {"ok": above and rising, "above": above, "rising": rising, "sma10": s10, "sma20": s20, "close": cl[-1]}
