"""
touch_reject_study.py —— "碰墙回落 / 碰板反弹"过滤对已开仓单的影响（用户 12/04 要求：过去 10 天、只看已开仓的单）
=====================================================================================================
现行规则的"受阻回落"只比较两根 5 分钟快照的现价。这里用开仓前的真实 1 分钟标的价
（/v1/options/contract-greeks-series 的 underlying_price_usd，每单 1 次配额，缓存后 0 配额）检查：
  悬崖（看跌）：开仓前 W 分钟内，现价碰到过天花板下方 tol 以内；开仓价比窗口最高点回落 ≥ pb；
                （可选）开仓价 ≤ 2 分钟前的价格（仍在朝目标走）。
  跳板（看涨）：镜像（碰到踏板上方 tol 以内、从窗口最低点反弹 ≥ pb、开仓价 ≥ 2 分钟前）。
只做"过滤"：满足条件的单保留、不满足的不开，比较保留 / 过滤掉的单的盈亏。不改变开仓时刻、不模拟新开的单。
逼空（SHORT_GAMMA_VACUUM_SQUEEZE）触发条件不同，单列不过滤。
注意：这些交易日都已看过，结果是样本内；参数定下来后要看 12/07 之后的样本外。

用法：python3 touch_reject_study.py [--days 10]
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import itertools
import json
import os

from config import SystemConfig
from yhs_client import YHSClient

ACT = ("CLIFF_STRUCTURE", "SPRINGBOARD_STRUCTURE")
NOTIONAL = 650.0


def b_trades(n_days: int) -> list[dict]:
    files = sorted(f for f in glob.glob("live/trades_2026-*.csv") if not f.endswith(("_A.csv", "_S.csv", "_L.csv", "_W.csv")))[-n_days:]
    out = []
    for f in files:
        with open(f, encoding="utf-8-sig") as fh:
            out += [r for r in csv.DictReader(fh) if r["position_id"].startswith("P")]
    return out


def underlying_path(client, cfg, day: str, contract: str) -> list[tuple[dt.datetime, float]]:
    core = contract.split(":")[-1]
    fp = os.path.join(cfg.data_dir, "cache", "greeks_1m", day, f"{core}.json")
    if os.path.exists(fp):
        payload = json.load(open(fp, encoding="utf-8"))
    else:
        payload = client.get(f"/v1/options/contract-greeks-series/{core}", {"from": day, "to": day, "interval": "1m"})
        if day < dt.date.today().isoformat():
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            json.dump(payload, open(fp, "w", encoding="utf-8"), ensure_ascii=False)
    rows = []
    for r in ((payload or {}).get("data") or {}).get("rows") or []:
        ts, S = r.get("snapshot_at"), r.get("underlying_price_usd")
        if ts and S and ts[11:16] != "09:30":
            rows.append((dt.datetime.fromisoformat(ts[:16]), float(S)))
    return sorted(rows)


def passes(r: dict, path, W: int, tol: float, pb: float, mom: bool) -> bool | None:
    t = dt.datetime.fromisoformat(r["entry_time"][:16])
    win = [s for ts, s in path if t - dt.timedelta(minutes=W) <= ts <= t]
    if len(win) < 3:
        return None
    S = win[-1]
    wall = float(r["bl_wall"])
    prev2 = next((s for ts, s in reversed(path) if ts <= t - dt.timedelta(minutes=2)), None)
    if r["bl_structure"] == "CLIFF_STRUCTURE":
        hi = max(win)
        ok = hi >= wall * (1 - tol) and S <= hi * (1 - pb)
        if mom and prev2 is not None:
            ok = ok and S <= prev2
    else:
        lo = min(win)
        ok = lo <= wall * (1 + tol) and S >= lo * (1 + pb)
        if mom and prev2 is not None:
            ok = ok and S >= prev2
    return ok


def stat(rs):
    if not rs:
        return "0 笔"
    roi = [float(r["realized_roi_pct"]) for r in rs]
    win = sum(x > 0 for x in roi)
    gw = sum(x for x in roi if x > 0)
    gl = -sum(x for x in roi if x < 0)
    pf = f"{gw / gl:.2f}" if gl else "∞"
    return f"{len(rs)} 笔，合计 {sum(roi) / 100 * NOTIONAL:+,.0f}（每笔 $650），胜率 {win / len(rs):.0%}，均 {sum(roi) / len(rs):+.1f}%，盈亏比 {pf}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--out", default="backtests/touch_reject_2026-12-04.md")
    a = ap.parse_args(argv)
    cfg = SystemConfig.load(None)
    client = YHSClient(cfg)
    trades = b_trades(a.days)
    act = [r for r in trades if r.get("bl_structure") in ACT and r.get("bl_wall")]
    sq = [r for r in trades if r.get("bl_structure") == "SHORT_GAMMA_VACUUM_SQUEEZE"]
    paths = {r["position_id"] + r["entry_time"]: underlying_path(client, cfg, r["entry_time"][:10], r["contract_symbol"]) for r in act}
    days = sorted({r["entry_time"][:10] for r in trades})
    lines = [f"# 碰墙回落 / 碰板反弹过滤：B 已开仓的悬崖 + 跳板（{days[0]} – {days[-1]}，{len(days)} 个交易日，样本内）", "",
             f"* 悬崖 + 跳板：{stat(act)}", f"* 逼空（不过滤，对照）：{stat(sq)}", "",
             "W = 开仓前看多少分钟；tol = 离墙多近算碰到；pb = 从窗口极值回落 / 反弹多少；mom = 开仓价比 2 分钟前仍朝目标走。", "",
             "| W | tol | pb | mom | 保留 | 过滤掉 |", "|---|---|---|---|---|---|"]
    grid = list(itertools.product((10, 15), (0.001, 0.002, 0.003), (0.001, 0.002, 0.003), (False, True)))
    res = []
    for W, tol, pb, mom in grid:
        keep, drop, nodata = [], [], 0
        for r in act:
            ok = passes(r, paths[r["position_id"] + r["entry_time"]], W, tol, pb, mom)
            if ok is None:
                nodata += 1
                keep.append(r)          # 没数据不过滤（保守）
            elif ok:
                keep.append(r)
            else:
                drop.append(r)
        res.append((W, tol, pb, mom, keep, drop))
        lines.append(f"| {W} | {tol * 100:.1f}% | {pb * 100:.1f}% | {'是' if mom else '否'} | {stat(keep)} | {stat(drop)} |")
    lines += ["", "## 逐笔（W=10、tol=0.2%、pb=0.2%、mom=是）", "",
              "| 日期 | 标的 | 结构 | 开仓 | 墙 | 开仓前 10 分钟最高/最低 | 开仓价 | 过滤 | ROI |", "|---|---|---|---|---|---|---|---|---|"]
    for r in act:
        p = paths[r["position_id"] + r["entry_time"]]
        t = dt.datetime.fromisoformat(r["entry_time"][:16])
        win = [s for ts, s in p if t - dt.timedelta(minutes=10) <= ts <= t]
        ok = passes(r, p, 10, 0.002, 0.002, True)
        lines.append(f"| {r['entry_time'][:10]} | {r['ticker']} | {'悬崖' if r['bl_structure'] == 'CLIFF_STRUCTURE' else '跳板'} | "
                     f"{r['entry_time'][11:16]} | {r['bl_wall']} | {f'{max(win):.2f} / {min(win):.2f}' if win else '—'} | "
                     f"{win[-1] if win else '—'} | {'无数据' if ok is None else ('保留' if ok else '过滤')} | {float(r['realized_roi_pct']):+.1f}% |")
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    open(a.out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines[:12 + len(grid)]))
    print(client.quota_summary() if hasattr(client, "quota_summary") else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
