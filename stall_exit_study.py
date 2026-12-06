"""
stall_exit_study.py —— "被钉住 / 没有进展就离场"对已开仓悬崖单的影响（用户 12/04 看 12/03 AMZN 257.5P 后要求回测）
=====================================================================================================
背景：12/03 AMZN 257.5P 开仓后价格被 260（天花板，持仓中由 +22.8M 长到 +29.7M）和 255 两个大正节点夹住，70 分钟只在
258.27–258.90 横盘；峰值 +7.7% 超过滞涨截断的 6% 门槛，最后 −12.2% 被棘轮软止损打掉。

做法（只改出场，开仓与其他出场全部用实盘真实结果；0 配额，缺缓存的合约每笔 1 次）：
* 持仓期间每分钟的可卖价：真实 IV + 真实标的价（contract-greeks-series 1m）做 BS 中间价，
  bid ≈ 中间价 × (1 − 实盘开仓价差 / 2)，ROI 相对实盘开仓价（中间价按开仓那分钟的比例校准到实盘开仓价）。
* 新规则在实盘平仓前触发 → 按触发那分钟重建的 bid 平；没触发 → 实盘结果不变。
* 实盘每 30 秒盯仓、这里每 1 分钟，触发时刻最多晚约 30 秒。
* 进展 = 现价朝目标走过的距离 / 开仓价到目标的距离（悬崖看跌：(开仓价 − 现价) / (开仓价 − 目标)）。
规则：
  P(N, X)    ：持仓 ≥ N 分钟、当前进展 < X% → 平（不管期间峰值）
  P(N, X)+亏 ：同上，且当前 ROI ≤ 0
  R(W, B, X) ：持仓 ≥ W 分钟、最近 W 分钟标的价高低差 ≤ B%（横盘）、当前进展 < X% → 平
Heatmap 节点（墙在长）历史只保留 3 个交易日，"两侧大正节点夹住"这一条回测不了，用纯价格版本 R 代替。
注意：这些交易日都已看过，结果是样本内。

用法：python3 stall_exit_study.py [--days 22]
"""
from __future__ import annotations

import argparse
import datetime as dt
import itertools
import os

from config import SystemConfig
from paper_trader import bs_price_greeks
from touch_reject_study import b_trades, NOTIONAL
from yhs_client import YHSClient
import json

ACT = ("CLIFF_STRUCTURE", "SPRINGBOARD_STRUCTURE")


def greeks_rows(client, cfg, day: str, contract: str):
    core = contract.split(":")[-1]
    fp = os.path.join(cfg.data_dir, "cache", "greeks_1m", day, f"{core}.json")
    if os.path.exists(fp):
        payload = json.load(open(fp, encoding="utf-8"))
    else:
        payload = client.get(f"/v1/options/contract-greeks-series/{core}", {"from": day, "to": day, "interval": "1m"})
        if day < dt.date.today().isoformat():
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            json.dump(payload, open(fp, "w", encoding="utf-8"), ensure_ascii=False)
    out = {}
    for r in ((payload or {}).get("data") or {}).get("rows") or []:
        ts, S, iv = r.get("snapshot_at"), r.get("underlying_price_usd"), r.get("implied_vol_pct")
        if ts and S and iv and ts[11:16] != "09:30":
            out[dt.datetime.fromisoformat(ts[:16])] = (float(S), float(iv))
    return out


def bs_mid(core: str, t: dt.datetime, S: float, iv: float, r: float) -> float:
    right, K = core[-9], int(core[-8:]) / 1000
    exp = dt.datetime.strptime(core[-15:-9], "%y%m%d").date()
    T = ((exp - t.date()).days + max(0, 16 * 60 - t.hour * 60 - t.minute) / (24 * 60)) / 365
    return bs_price_greeks(S, K, T, r, iv, right == "C")[0]


def build(r: dict, g: dict, rate: float):
    """[(持仓分钟, 标的价, 重建 ROI%)]，开仓后第 1 分钟到实盘平仓那一分钟（不含）。"""
    core = r["contract_symbol"].split(":")[-1]
    t0 = dt.datetime.fromisoformat(r["entry_time"][:16])
    t1 = dt.datetime.fromisoformat(r["exit_time"][:16])
    if t0 not in g:
        return None, None
    px0 = float(r["entry_option_price"])
    sp = float(r["entry_spread_pct"] or 0) / 100
    scale = px0 / bs_mid(core, t0, *g[t0], rate)          # 开仓那分钟校准（实盘开仓价 = 买入价）
    path = []
    t = t0 + dt.timedelta(minutes=1)
    while t <= t1:
        if t in g:
            mid = bs_mid(core, t, *g[t], rate) * scale
            bid = mid * (1 - sp / 2) / (1 + sp / 2)        # 开仓价按 ask 计，中间价 = ask / (1 + s/2)
            path.append((int((t - t0).total_seconds() // 60), g[t][0], (bid / px0 - 1) * 100))
        t += dt.timedelta(minutes=1)
    calib = path[-1][2] if path and path[-1][0] == int((t1 - t0).total_seconds() // 60) else None
    return path[:-1] if calib is not None else path, calib


def progress(r, S):
    e, tgt = float(r["entry_spot"]), float(r["bl_target"])
    d = e - tgt
    return (e - S) / d if d else 0.0


def rule_exit(r, path, kind, a, b, c=None):
    for i, (m, S, roi) in enumerate(path):
        pr = progress(r, S)
        if kind == "P":
            N, X = a, b
            if m >= N and pr < X / 100 and (c is None or roi <= 0):
                return m, roi
        else:
            W, B, X = a, b, c
            if m < W:
                continue
            win = [s for mm, s, _ in path[: i + 1] if mm > m - W]
            if win and (max(win) - min(win)) / S <= B / 100 and pr < X / 100:
                return m, roi
    return None


def stat(rois):
    if not rois:
        return "0 笔"
    w = sum(x > 0 for x in rois)
    gw = sum(x for x in rois if x > 0)
    gl = -sum(x for x in rois if x < 0)
    pf = f"{gw / gl:.2f}" if gl else "∞"
    return f"{len(rois)} 笔 {sum(rois) / 100 * NOTIONAL:+,.0f}，胜率 {w / len(rois):.0%}，盈亏比 {pf}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=22)
    ap.add_argument("--out", default="backtests/stall_exit_2026-12-06.md")
    a = ap.parse_args(argv)
    cfg = SystemConfig.load(None)
    client = YHSClient(cfg)
    trades = [r for r in b_trades(a.days) if r.get("bl_structure") in ACT and r.get("bl_target")]
    days = sorted({r["entry_time"][:10] for r in trades})
    data, calib_err, nodata = [], [], []
    for r in trades:
        g = greeks_rows(client, cfg, r["entry_time"][:10], r["contract_symbol"])
        path, calib = build(r, g, cfg.risk_free_rate)
        if path is None:
            nodata.append(r)
            continue
        if calib is not None:
            calib_err.append(calib - float(r["realized_roi_pct"]))
        data.append((r, path))

    rules = []
    for N, X in itertools.product((15, 20, 25, 30, 40), (10, 20, 30)):
        rules.append((f"P 持仓≥{N}分 进展<{X}%", "P", N, X, None))
        rules.append((f"P 持仓≥{N}分 进展<{X}% 且亏", "P", N, X, True))
    for W, B, X in itertools.product((15, 20, 30), (0.2, 0.3, 0.4), (20, 30)):
        rules.append((f"R 最近{W}分横盘≤{B}% 进展<{X}%", "R", W, B, X))

    def run(rule, struct):
        _, kind, p1, p2, p3 = rule
        new, hit = [], []
        for r, path in data:
            if r["bl_structure"] != struct:
                continue
            act = float(r["realized_roi_pct"])
            ex = rule_exit(r, path, kind, p1, p2, p3)
            if ex is None:
                new.append(act)
            else:
                new.append(ex[1])
                hit.append((r, ex, act))
        return new, hit

    base = {s: [float(r["realized_roi_pct"]) for r, _ in data if r["bl_structure"] == s] for s in ACT}
    mae = sum(abs(x) for x in calib_err) / len(calib_err) if calib_err else float("nan")
    lines = [f"# 没有进展就离场：B 已开仓的悬崖 + 跳板（{days[0]} – {days[-1]}，{len(days)} 个交易日，样本内）", "",
             "只改出场：持仓期间每分钟用真实 IV + 真实标的价（1 分钟）重建可卖价；新规则在实盘平仓前触发就按那分钟平，否则实盘结果不变。"
             "每笔按 $650 归一化。实盘每 30 秒盯仓，这里每分钟。", "",
             f"* 重建误差（重建 ROI vs 实盘平仓 ROI，同一分钟）：平均绝对误差 {mae:.1f} 个百分点（{len(calib_err)} 笔可对）",
             f"* 没有数据跳过：{len(nodata)} 笔", "",
             f"* 悬崖基准：{stat(base['CLIFF_STRUCTURE'])}", f"* 跳板基准：{stat(base['SPRINGBOARD_STRUCTURE'])}", "",
             "P = 持仓满 N 分钟、现价朝目标走过的距离不到全程的 X% 就平（不管期间峰值）；R = 最近 W 分钟标的价高低差 ≤ B%（横盘）且进展 < X%。", "",
             "| 规则 | 悬崖 | 悬崖变化 | 触发笔数（改善/变差） | 跳板 | 跳板变化 |", "|---|---|---|---|---|---|"]
    res = []
    for rule in rules:
        cn, ch = run(rule, "CLIFF_STRUCTURE")
        sn, _ = run(rule, "SPRINGBOARD_STRUCTURE")
        dc = (sum(cn) - sum(base["CLIFF_STRUCTURE"])) / 100 * NOTIONAL
        ds = (sum(sn) - sum(base["SPRINGBOARD_STRUCTURE"])) / 100 * NOTIONAL
        better = sum(ex[1] > act for _, ex, act in ch)
        res.append((dc, rule, ch))
        lines.append(f"| {rule[0]} | {stat(cn)} | {dc:+,.0f} | {len(ch)}（{better}/{len(ch) - better}） | {stat(sn)} | {ds:+,.0f} |")
    res.sort(key=lambda x: -x[0])
    for dc, rule, ch in res[:3]:
        lines += ["", f"## 逐笔：{rule[0]}（悬崖 {dc:+,.0f}）", "",
                  "| 日期 | 标的 | 合约 | 开仓 | 实盘出场 | 实盘 ROI | 新规则平仓（持仓分钟） | 新 ROI |", "|---|---|---|---|---|---|---|---|"]
        for r, ex, act in ch:
            lines.append(f"| {r['entry_time'][:10]} | {r['ticker']} | {r['contract_symbol'].split(':')[-1]} | {r['entry_time'][11:16]} | "
                         f"{r['exit_time'][11:16]} {r['exit_reason']} | {act:+.1f}% | {ex[0]} 分 | {ex[1]:+.1f}% |")
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    open(a.out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(client.quota_summary() if hasattr(client, "quota_summary") else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
