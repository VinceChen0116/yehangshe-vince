"""
oos_report.py —— 回放 / 实盘结果按"样本内 / 样本外"分开统计（0 配额，只读交易明细）
==================================================================================
* 回放：用 --exclude 写明这次回放没包含哪些规则（如 bl_spr25_q 是 25% 价差，没有 spread_8）。
  包含的规则里最晚的"决定日"= 截止日；截止日及以前 = 样本内，之后 = 样本外。结论只看样本外。
* 实盘：每天用的是当时已生效的规则，天然是那套规则的样本外；按规则版本分段列出。
* 金额按 ROI × $650 / 笔归一（10/20 实盘每笔 1 张、之后按金额开仓，直接加美元不可比）。
* 实盘日志里"买卖价差 … 不开仓"的次数按天列出（8% 价差上限的样本外证据）。
用法：python3 oos_report.py                                  # 只看实盘（每日收盘后，0 配额）
     python3 oos_report.py --name bl_spr25_q --exclude spread_8
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import os
import re
import sys
from zoneinfo import ZoneInfo

from rules_registry import EXCLUDED_TRADES, RULES, active_on

UNIT = 650.0
PARALLEL_START = dt.date(2026, 11, 16)   # 旧规则 L 账户与 baseline B 并行实盘起始日（用户 11/16 定；11/30 起停掉 L，最后一天 11/27）


def load(pattern: str, exclude=()) -> list[dict]:
    rows = []
    for f in sorted(glob.glob(pattern)):
        if f.endswith(("_A.csv", "_L.csv", "_S.csv", "_W.csv")):
            continue            # A 账户（严格异动）与 B 重复；L 是并行的旧规则账户、S 是影子组（单独统计）。只算 B
        with open(f, encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                if r.get("position_id") in exclude:
                    continue
                try:
                    roi = float(r["realized_roi_pct"])
                except (KeyError, ValueError):
                    continue
                rows.append(dict(day=dt.date.fromisoformat(r["entry_time"][:10]), roi=roi))
    return rows


def load_live() -> list[dict]:
    """实盘逐笔收益率。某天没有交易明细（进程异常退出没导出 CSV，如 10/29）就从 logs/live_<日期>.log 的平仓记录重建；
    A、B 账户同一信号同一秒平仓会各记一行，按（标的、方向、平仓分钟、ROI）去重。"""
    rows = load(os.path.join("live", "trades_*.csv"), exclude=EXCLUDED_TRADES)
    have = {r["day"] for r in rows}
    for f in sorted(glob.glob(os.path.join("logs", "live_????-??-??.log"))):
        day = dt.date.fromisoformat(os.path.basename(f)[5:15])
        if day in have:
            continue
        if day >= PARALLEL_START:
            # 11/16 起日志里还有 L 账户（旧规则）的平仓，格式与 B 相同、分不出账户，不能重建；
            # B 当天没有已平仓交易时本来就不导出 CSV（日志里有"无已平仓交易"），按 0 笔处理
            continue
        seen = set()
        with open(f, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                m = re.search(r"^(\d\d:\d\d):\d\d .*阶段4·平仓】\S+ (\S+) (\S+) \|.*\| ROI ([+-]?[\d.]+)%", ln)
                if m and m.groups() not in seen:
                    seen.add(m.groups())
                    rows.append(dict(day=day, roi=float(m.group(4)), rebuilt=True))
    return rows


def parallel_section() -> list[str]:
    """B（baseline）与 L（旧规则）同一标的池、同一份 Heatmap、同样按金额开仓，只比两边都有交易明细的天。"""
    days = sorted({os.path.basename(f)[7:17] for f in glob.glob(os.path.join("live", "trades_????-??-??_L.csv"))
                   if os.path.basename(f)[7:17] >= str(PARALLEL_START)})
    out = ["", f"## 并行对比：B（baseline） vs L（旧规则）（{PARALLEL_START} 起，同一标的池、每笔约 $650）", ""]
    if not days:
        return out + ["> 还没有并行交易日。"]
    rows = {"B": [], "L": []}
    for d in days:
        for k, f in (("B", f"trades_{d}.csv"), ("L", f"trades_{d}_L.csv")):
            p = os.path.join("live", f)
            if os.path.exists(p):
                with open(p, encoding="utf-8-sig") as fh:
                    for r in csv.DictReader(fh):
                        rows[k].append(dict(day=dt.date.fromisoformat(r["entry_time"][:10]), roi=float(r["realized_roi_pct"]),
                                            pnl=float(r["realized_pnl"])))
    out += [HEAD.replace("| 段 |", "| 账户 |", 1).replace("|---|", "|---|", 1)]
    for k, name in (("B", "B baseline"), ("L", "L 旧规则")):
        out.append(f"| {name}（实际 ${sum(r['pnl'] for r in rows[k]):+,.0f}） " + stats(rows[k]))
    out += ["", "| 日期 | B 笔数 | B 实际盈亏 | L 笔数 | L 实际盈亏 |", "|---|---|---|---|---|"]
    for d in days:
        b = [r for r in rows["B"] if str(r["day"]) == d]
        l = [r for r in rows["L"] if str(r["day"]) == d]
        out.append(f"| {d} | {len(b)} | {sum(r['pnl'] for r in b):+,.0f} | {len(l)} | {sum(r['pnl'] for r in l):+,.0f} |")
    return out


SHADOW_START = dt.date(2026, 12, 3)   # 影子组 S（悬崖 / 跳板放宽锁利）起始日（用户 12/02 定，跑约半个月再看）


def _trades(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig") as fh:
        return [r for r in csv.DictReader(fh) if r.get("position_id") not in EXCLUDED_TRADES]


def excluded_section() -> list[str]:
    """被剔除的单逐笔列出（不藏起来）。"""
    rows = []
    for d in sorted({i[1:5] + "-" + i[5:7] + "-" + i[7:9] for i in EXCLUDED_TRADES}):
        for f in sorted(glob.glob(os.path.join("live", f"trades_{d}*.csv"))):
            with open(f, encoding="utf-8-sig") as fh:
                rows += [r for r in csv.DictReader(fh) if r.get("position_id") in EXCLUDED_TRADES]
    if not rows:
        return []
    return ["## 已剔除、不计入以上统计的单", "", "| 编号 | 标的 | 开仓 | ROI | 实际盈亏 | 原因 |", "|---|---|---|---|---|---|"] + [
        f"| {r['position_id']} | {r['ticker']} | {r['entry_time'][11:16]} | {float(r['realized_roi_pct']):+.1f}% | "
        f"{float(r['realized_pnl']):+,.0f} | {EXCLUDED_TRADES[r['position_id']]} |" for r in rows] + [""]


def shadow_section() -> list[str]:
    """B（现行规则） vs S（影子组：悬崖 / 跳板峰值 < 40% 只保本不锁利）。按（标的、开仓分钟、方向）配对逐笔比较；
    S 拿得更久，之后的同票冷却 / 每天 2 笔会和 B 分叉，未配对的单单列。"""
    days = sorted({os.path.basename(f)[7:17] for f in glob.glob(os.path.join("live", "trades_????-??-??_S.csv"))
                   if os.path.basename(f)[7:17] >= str(SHADOW_START)})
    out = ["", f"## 影子组 S vs B（{SHADOW_START} 起；S 只改悬崖 / 跳板：峰值 < 40% 时只保本 +3%，不按棘轮锁利、现货不锁 50%）", ""]
    if not days:
        return out + ["> 还没有影子组交易日。"]
    allb, alls, pairs, only_b, only_s = [], [], [], [], []
    for d in days:
        b = _trades(os.path.join("live", f"trades_{d}.csv"))
        sh = _trades(os.path.join("live", f"trades_{d}_S.csv"))
        allb += b
        alls += sh
        # 同一信号 B、S 依次开仓，开仓时刻可能差 1 分钟（12/03 13:20 / 13:21）：按（标的、方向、合约）配对，开仓时间相差 ≤ 2 分钟
        tmin = lambda r: dt.datetime.fromisoformat(r["entry_time"])
        left = list(sh)
        for r in b:
            m = next((x for x in left if x["ticker"] == r["ticker"] and x["action"] == r["action"]
                      and x.get("contract_symbol") == r.get("contract_symbol")
                      and abs((tmin(x) - tmin(r)).total_seconds()) <= 120), None)
            if m is None:
                only_b.append(r)
            else:
                left.remove(m)
                pairs.append((r, m))
        only_s += left
    def roi_rows(rs):
        return [dict(day=dt.date.fromisoformat(r["entry_time"][:10]), roi=float(r["realized_roi_pct"])) for r in rs]
    act = lambda rs: [r for r in rs if r.get("bl_structure") in ("CLIFF_STRUCTURE", "SPRINGBOARD_STRUCTURE")]
    out += [HEAD.replace("| 段 |", "| 账户 |", 1)]
    for name, rs in (("B 全部", allb), ("S 全部", alls), ("B 悬崖+跳板", act(allb)), ("S 悬崖+跳板", act(alls))):
        out.append(f"| {name}（实际 ${sum(float(r['realized_pnl']) for r in rs):+,.0f}） " + stats(roi_rows(rs)))
    diff = [p for p in pairs if p[0]["realized_roi_pct"] != p[1]["realized_roi_pct"]]
    out += ["", f"同一笔单（配对 {len(pairs)} 笔）出场不同的 {len(diff)} 笔：", "",
            "| 日期 | 标的 | 结构 | B 出场 | B ROI | S 出场 | S ROI | 差（S−B） |", "|---|---|---|---|---|---|---|---|"]
    for b, sh in sorted(diff, key=lambda p: p[0]["entry_time"]):
        rb, rs_ = float(b["realized_roi_pct"]), float(sh["realized_roi_pct"])
        out.append(f"| {b['entry_time'][:16].replace('T', ' ')} | {b['ticker']} | {b.get('bl_structure', '')[:5]} | "
                   f"{b['exit_time'][11:16]} {b['exit_reason']} | {rb:+.1f}% | {sh['exit_time'][11:16]} {sh['exit_reason']} | {rs_:+.1f}% | {rs_ - rb:+.1f} |")
    if only_b or only_s:
        out += ["", f"只在 B 开的 {len(only_b)} 笔、只在 S 开的 {len(only_s)} 笔（S 持仓更久导致同票冷却 / 每天 2 笔分叉）：" +
                "、".join(f"{r['entry_time'][5:16].replace('T', ' ')} {r['ticker']}（B {float(r['realized_roi_pct']):+.0f}%）" for r in only_b) +
                ("；" if only_b and only_s else "") +
                "、".join(f"{r['entry_time'][5:16].replace('T', ' ')} {r['ticker']}（S {float(r['realized_roi_pct']):+.0f}%）" for r in only_s)]
    return out


SHADOW_W_START = dt.date(2026, 12, 22)   # 影子组 W（墙体迁移同向不开仓）起始日（用户 12/21 定）


def _aligned(r: dict) -> bool:
    return (r.get("action"), r.get("bl_migration")) in (("BUY_CALL", "MIGRATING_UP"), ("BUY_PUT", "MIGRATING_DOWN"))


def shadow_w_section(live_dir: str = "live") -> list[str]:
    """B vs W（同规则，墙体迁移同向不开仓）。W 当天没有平仓就没有明细文件，按 0 笔算，所以交易日按 B、W 任一有明细计。"""
    days = sorted({os.path.basename(f)[7:17] for f in glob.glob(os.path.join(live_dir, "trades_????-??-??*.csv"))
                   if os.path.basename(f)[17:] in (".csv", "_W.csv") and os.path.basename(f)[7:17] >= str(SHADOW_W_START)})
    out = ["", f"## 影子组 W vs B（{SHADOW_W_START} 起；W 只多一条：墙体迁移同向不开仓）", ""]
    if not days:
        return out + ["> 还没有影子组 W 交易日。"]
    b = [r for d in days for r in _trades(os.path.join(live_dir, f"trades_{d}.csv"))]
    w = [r for d in days for r in _trades(os.path.join(live_dir, f"trades_{d}_W.csv"))]
    skipped = [r for r in b if _aligned(r)]
    out += [HEAD.replace("| 段 |", "| 账户 |", 1)]
    for name, rs in (("B 全部", b), ("W 全部", w), ("B 里墙体迁移同向的（W 不开）", skipped)):
        out.append(f"| {name}（实际 ${sum(float(r['realized_pnl']) for r in rs):+,.0f}） " + stats(
            [dict(day=dt.date.fromisoformat(r["entry_time"][:10]), roi=float(r["realized_roi_pct"])) for r in rs]))
    if skipped:
        out += ["", "W 没开的：" + "、".join(f"{r['entry_time'][5:16].replace('T', ' ')} {r['ticker']}（B {float(r['realized_roi_pct']):+.0f}%，"
                                       f"{float(r['realized_pnl']):+,.0f}）" for r in skipped)]
    return out


def stats(rows: list[dict]) -> str:
    if not rows:
        return "| 0 | 0 | — | — | — | — | — |"
    days = len({r["day"] for r in rows})
    pnl = [r["roi"] / 100 * UNIT for r in rows]
    gain, loss = sum(p for p in pnl if p > 0), -sum(p for p in pnl if p < 0)
    pf = f"{gain / loss:.2f}" if loss > 0 else "∞"
    win = 100 * sum(p > 0 for p in pnl) / len(pnl)
    return (f"| {days} | {len(rows)} | {sum(pnl):+,.0f} | {sum(pnl) / days:+,.0f} | {win:.0f}% | "
            f"{sum(r['roi'] for r in rows) / len(rows):+.1f}% | {pf} |")


HEAD = "| 段 | 天数 | 笔数 | 合计（$650/笔） | 日均 | 胜率 | 平均 ROI | 盈亏比 |\n|---|---|---|---|---|---|---|---|"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", help="backtests/exp/<name>；不给就只统计实盘")
    ap.add_argument("--exclude", default="", help="这次回放没有包含的规则 key，逗号分隔（见 rules_registry.py）")
    args = ap.parse_args(argv)
    excluded = {k for k in args.exclude.split(",") if k}
    unknown = excluded - {r.key for r in RULES}
    if unknown:
        print(f"未登记的规则：{unknown}")
        return 1
    included = [r for r in RULES if r.key not in excluded]
    cutoff = max(r.decided for r in included)
    core = next(r for r in RULES if r.key == "bl_core").decided

    out = []
    rep = load(os.path.join("backtests", "exp", args.name, "trades_*.csv")) if args.name else []
    if args.name:
        out += [f"# 样本内 / 样本外：{args.name}", "",
           f"回放包含的规则：{', '.join(r.key for r in included)}" + (f"；不含：{', '.join(sorted(excluded))}" if excluded else ""),
           f"截止日（包含规则里最晚的决定日）= {cutoff}；之后的交易日才是样本外。", "",
           "## 回放", "", HEAD,
           f"| 样本内：核心规则定规则用的天（≤ {core}） " + stats([r for r in rep if r["day"] <= core]),
           f"| 样本内：之后补充规则用过的天（{core} < 日期 ≤ {cutoff}） " + stats([r for r in rep if core < r["day"] <= cutoff]),
           f"| **样本外（> {cutoff}）** " + stats([r for r in rep if r["day"] > cutoff]), ""]
    else:
        out += ["# 样本内 / 样本外：实盘", ""]
    if args.name and not [r for r in rep if r["day"] > cutoff]:
        out += ["> 这套规则还没有样本外的交易日，回放结果不能当证据。", ""]

    live = load_live()
    live = [r for r in live if r["day"] >= next(r for r in RULES if r.key == "bl_core").effective]
    out += ["## 实盘（每天用当时已生效的规则，天然是那套规则的样本外）", ""]
    rebuilt = sorted({str(r["day"]) for r in live if r.get("rebuilt")})
    if rebuilt:
        out += [f"> {'、'.join(rebuilt)} 没有交易明细（进程异常退出），收益率由实盘日志的平仓记录重建。", ""]
    n_ex = sum(k.startswith("P") for k in EXCLUDED_TRADES)
    if n_ex:
        out += [f"> 剔除 {n_ex} 笔程序故障造成的单，见文末「已剔除」。", ""]
    out += [HEAD]
    eras = sorted({r.effective for r in RULES})
    for i, start in enumerate(eras):
        end = eras[i + 1] if i + 1 < len(eras) else None
        seg = [r for r in live if r["day"] >= start and (end is None or r["day"] < end)]
        keys = ", ".join(r.key for r in active_on(start))
        span = f"{start}" + (f" – {end - dt.timedelta(days=1)}" if end else " 起")
        out.append(f"| {span}（{keys}） " + stats(seg))
    out += ["", "## 每条规则的样本外天数", "", "| 规则 | 决定日 | 实盘样本外天数 |" + (" 回放样本外天数 |" if rep else ""),
            "|---|---|---|" + ("---|" if rep else "")]
    live_days = sorted({r["day"] for r in live})
    rep_days = sorted({r["day"] for r in rep})
    for r in RULES:
        line = f"| {r.key}：{r.name} | {r.decided} | {sum(d > r.decided for d in live_days)} |"
        out.append(line + (f" {sum(d > r.decided for d in rep_days)} |" if rep else ""))
    spread = next(r for r in RULES if r.key == "spread_8")
    out += parallel_section()
    out += shadow_section()
    out += shadow_w_section()
    s10 = next((r for r in RULES if r.key == "spread_10"), None)
    out += ["", f"## 价差上限挡掉的信号（实盘日志，{spread.effective} 起为 8%" + (f"，{s10.effective} 起为 10%" if s10 else "") + "）", "", "| 日期 | 次数 | 合约 |", "|---|---|---|"]
    for f in sorted(glob.glob(os.path.join("logs", "live_????-??-??.log"))):
        day = os.path.basename(f)[5:15]
        if day < str(spread.effective):
            continue
        with open(f, encoding="utf-8", errors="replace") as fh:
            seen, hits = set(), []
            for ln in fh:
                m = re.search(r"^(\d\d:\d\d):\d\d .*放弃】\S+ (\S+) 买卖价差 (\d+)%", ln)
                if not m:
                    continue
                # 日志时间是 UTC；A、B 两个账户共用同一信号，同一分钟同一合约只记一次
                utc = dt.datetime.fromisoformat(f"{day}T{m.group(1)}").replace(tzinfo=dt.timezone.utc)
                et = utc.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M")
                if (et, m.group(2)) in seen:
                    continue
                seen.add((et, m.group(2)))
                hits.append(f"{et} {m.group(2).split(':')[-1]}（{m.group(3)}%）")
        out.append(f"| {day} | {len(hits)} | {'、'.join(hits) or '—'} |")
    out += [""] + excluded_section()
    text = "\n".join(out) + "\n"
    os.makedirs(os.path.join("backtests", "oos"), exist_ok=True)
    with open(os.path.join("backtests", "oos", f"{args.name or 'live'}.md"), "w", encoding="utf-8") as fh:
        fh.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
