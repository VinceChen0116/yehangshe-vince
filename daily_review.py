"""
daily_review.py —— 每天收盘后自动复盘（0 配额），只发 Discord（用户 12/04 定）
===========================================================================
用户 12/03 要"每天收盘后自己复盘然后改模型"；按项目守则（结论只看样本外、规则由用户定），改成：
每天自动复盘 + 自动跟踪候选；候选攒到 MIN_SAMPLES（30）笔样本外、且结果站得住时，在 Discord 标"需要你决定"，
由用户拍板后才改规则（改时在 rules_registry 登记）。本脚本从不改任何规则或参数。

复盘内容：
1. 实盘 B / 影子组 S 当天每笔：峰值、平仓、回吐（峰值 − 平仓）。
2. Flow Pulse（yehangshe-vince-2 观察页）各类标记之后 5 / 15 / 30 分钟 SPX 的同向走势：
   正式点火 ⚡、反转确认 ↺、灰色 ⚡（差 ≤3 分 / 追涨保护 / 价未跟上 / 其他）、微结构 ◆ 已验证拐点。
   "同向 ≥ 3 点"算有效（SPX 点数，标记时刻的现价为起点；现价序列 = Flow Pulse 每 5 秒的脉冲记录）。
3. 候选（CANDIDATES）：登记日之后的样本才计数（样本外）。

数据：本仓库 live/trades_<日>.csv / _S.csv；yehangshe-vince-2 的 signals/flow_pulse_<YYYYMMDD>.jsonl(.gz)、
flow_pulse_events_<YYYYMMDD>.jsonl、micro_<YYYYMMDD>.jsonl（GEX_DIR，默认 /home/user/yehangshe-vince-2）。

用法：python3 daily_review.py [--day 2026-12-04] [--discord]
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime as dt
import glob
import gzip
import json
import os
import sys

GEX_DIR = os.environ.get("GEX_DIR", "/home/user/yehangshe-vince-2")
MIN_SAMPLES = 30                 # 用户 12/04 定：候选至少 30 笔样本外才提给用户
HIT_PTS = 3.0                    # 15 分钟同向 ≥ 3 点 = 有效
HORIZONS = (5, 15, 30)           # 分钟
NEAR_SCORE, NEAR_GATES, IGN_SCORE, BUCKET_MS = 60, 3, 65, 300_000   # 与 flowpulse 一致（下面会尝试从对方仓库读取）

# 候选：登记日（含）之后的样本才计数。条件满足只代表"值得提给用户"，不自动生效。
CANDIDATES = [
    {"id": "fp_near_3", "since": "2026-12-04", "kind": "near_short",
     "title": "灰色 ⚡ 差 ≤3 分 → 考虑把点火分数线从 65 降到 62",
     "ready": "笔数 ≥ 30 且 15 分钟有效率 ≥ 正式点火的有效率"},
    {"id": "fp_chase_guard", "since": "2026-12-04", "kind": "near_chase",
     "title": "追涨保护压下的点火 → 考虑放宽追涨保护（涨 ≥10 点不追）",
     "ready": "笔数 ≥ 30 且 15 分钟有效率 ≥ 正式点火的有效率"},
    {"id": "fp_price_lag", "since": "2026-12-04", "kind": "near_lag",
     "title": "分数够但价未跟上 → 考虑去掉/放宽\"价格已同向走 2.5 点\"的要求",
     "ready": "笔数 ≥ 30 且 15 分钟有效率 ≥ 正式点火的有效率"},
]

try:   # 阈值以对方仓库为准
    sys.path.insert(0, GEX_DIR)
    from flowpulse.core import IGN_SCORE, PULSE_BUCKET_MS as BUCKET_MS   # noqa: F811
    from flowpulse.feed import NEAR_GATES, NEAR_SCORE                    # noqa: F811
except Exception:  # noqa: BLE001
    pass
finally:
    if sys.path and sys.path[0] == GEX_DIR:
        sys.path.pop(0)


# ----------------------------------------------------------------------------- 读数据
def _jsonl(path):
    if not os.path.exists(path):
        return []
    op = gzip.open if path.endswith(".gz") else open
    out = []
    with op(path, "rt", encoding="utf-8") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def pulses(day: dt.date) -> list[dict]:
    base = os.path.join(GEX_DIR, "signals", f"flow_pulse_{day:%Y%m%d}.jsonl")
    return _jsonl(base) or _jsonl(base + ".gz")


def fp_days() -> list[dt.date]:
    out = set()
    for p in glob.glob(os.path.join(GEX_DIR, "signals", "flow_pulse_2*.jsonl*")):
        b = os.path.basename(p)[len("flow_pulse_"):][:8]
        if b.isdigit():
            out.add(dt.date(int(b[:4]), int(b[4:6]), int(b[6:])))
    return sorted(out)


def near_markers(ps: list[dict], fired: set) -> list[dict]:
    """与观察页灰色 ⚡ 同口径：TREND_WATCH、分数 ≥ NEAR_SCORE、对齐 ≥ NEAR_GATES；同 5 分钟桶同方向取最高分；该桶已点火的不算。"""
    best: dict = {}
    for p in ps:
        if (p.get("state") != "TREND_WATCH" or not p.get("direction") or p.get("ts") is None
                or (p.get("lead_score") or 0) < NEAR_SCORE or (p.get("aligned_gates") or 0) < NEAR_GATES):
            continue
        k = (p["ts"] // BUCKET_MS, p["direction"])
        if k in fired:
            continue
        if k not in best or p["lead_score"] > best[k]["lead_score"]:
            best[k] = p
    out = []
    for p in best.values():
        rs = p.get("reasons") or []
        if "overextended_call_chase_suppressed" in rs:
            kind = "near_chase"
        elif "put_breakdown_blocked_positive_gamma" in rs:
            kind = "near_gamma"
        elif p["lead_score"] >= IGN_SCORE:
            kind = "near_lag"
        elif p["lead_score"] >= IGN_SCORE - 3:
            kind = "near_short"
        else:
            kind = "near_other"
        out.append({"ts": p["ts"], "time": p.get("time_et", ""), "dir": p["direction"], "spot": p.get("spot"),
                    "kind": kind, "score": p["lead_score"]})
    return out


def markers(day: dt.date) -> tuple[list[dict], list]:
    """当天所有标记 + 现价序列 [(ts_ms, spot)]。"""
    ps = pulses(day)
    series = sorted((p["ts"], p["spot"]) for p in ps if p.get("ts") and p.get("spot"))
    evs = _jsonl(os.path.join(GEX_DIR, "signals", f"flow_pulse_events_{day:%Y%m%d}.jsonl"))
    fired = {(e["ts"] // BUCKET_MS, e["direction"]) for e in evs if e.get("state") == "TREND_IGNITION"}
    out = [{"ts": e["ts"], "time": e.get("time_et", ""), "dir": e["direction"], "spot": e.get("spot"), "score": e.get("lead_score"),
            "kind": "ignition" if e["state"] == "TREND_IGNITION" else "reversal"} for e in evs]
    out += near_markers(ps, fired)
    for s in _jsonl(os.path.join(GEX_DIR, "signals", f"micro_{day:%Y%m%d}.jsonl")):
        if s.get("validated") and s.get("dir") in ("BULL", "BEAR"):
            out.append({"ts": int(s["ts"] * 1000), "time": "", "dir": "CALL" if s["dir"] == "BULL" else "PUT",
                        "spot": s.get("spot"), "kind": "micro", "score": None, "label": s.get("label")})
    return sorted(out, key=lambda m: m["ts"]), series


def follow(m: dict, series: list) -> dict:
    """标记之后 h 分钟的同向点数（看涨为正方向）。序列不够长（收盘前不足 h 分钟）记 None。"""
    ts = [t for t, _ in series]
    sign = 1 if m["dir"] == "CALL" else -1
    out = {}
    for h in HORIZONS:
        tgt = m["ts"] + h * 60_000
        i = bisect.bisect_left(ts, tgt)
        if i >= len(ts) or ts[i] - tgt > 60_000 or m.get("spot") is None:
            out[h] = None
        else:
            out[h] = round(sign * (series[i][1] - m["spot"]), 2)
    return out


def summarize(ms: list[dict]) -> dict:
    v = [m["f"][15] for m in ms if m["f"].get(15) is not None]
    if not v:
        return {"n": 0}
    return {"n": len(v), "hit": sum(x >= HIT_PTS for x in v) / len(v), "bad": sum(x <= -HIT_PTS for x in v) / len(v),
            "avg15": sum(v) / len(v),
            "avg5": _avg([m["f"][5] for m in ms]), "avg30": _avg([m["f"][30] for m in ms])}


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


# ----------------------------------------------------------------------------- 实盘交易
def trades(day: dt.date, suffix: str = "") -> list[dict]:
    p = os.path.join("live", f"trades_{day}{suffix}.csv")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


STRUCT_CN = {"CLIFF_STRUCTURE": "悬崖", "SPRINGBOARD_STRUCTURE": "跳板", "SHORT_GAMMA_VACUUM_SQUEEZE": "挤压"}
REASON_CN = {}
try:
    from baseline import REASON_CN   # noqa: F811
except Exception:  # noqa: BLE001
    pass


def trade_lines(rows: list[dict]) -> list[str]:
    out = []
    for r in rows:
        peak, roi = float(r["peak_roi_pct"]), float(r["realized_roi_pct"])
        give = peak - roi
        out.append(f"• {r['entry_time'][11:16]}→{r['exit_time'][11:16]} {r['ticker']} {STRUCT_CN.get(r.get('bl_structure'), r.get('bl_structure') or '')}"
                   f"{'Call' if r['action'] == 'BUY_CALL' else 'Put'} | {REASON_CN.get(r['exit_reason'], r['exit_reason'])} "
                   f"{roi:+.1f}%（峰值 {peak:+.1f}%{'，回吐 %.0f 点' % give if give >= 15 else ''}）| ${float(r['realized_pnl']):+.0f}")
    return out


# ----------------------------------------------------------------------------- 报告
KIND_CN = {"ignition": "⚡ 正式点火", "reversal": "↺ 反转确认", "near_short": "灰⚡ 差 ≤3 分", "near_chase": "灰⚡ 追涨保护",
           "near_lag": "灰⚡ 价未跟上", "near_gamma": "灰⚡ 正γ保护", "near_other": "灰⚡ 差 4–5 分", "micro": "◆ 微结构拐点"}


def fmt_stat(s: dict) -> str:
    if not s.get("n"):
        return "0 个"
    f = lambda x: "—" if x is None else f"{x:+.1f}"
    return (f"{s['n']} 个，15 分钟同向 ≥{HIT_PTS:.0f} 点 {s['hit']:.0%}、反向 ≥{HIT_PTS:.0f} 点 {s['bad']:.0%}；"
            f"平均同向 5/15/30 分钟 {f(s['avg5'])} / {f(s['avg15'])} / {f(s['avg30'])} 点")


def build(day: dt.date) -> str:
    lines = [f"🔁 **{day} 收盘复盘**（自动 · 0 配额 · 只统计，不改规则）"]
    b, s = trades(day), trades(day, "_S")
    if b:
        tot = sum(float(r["realized_pnl"]) for r in b)
        lines.append(f"**实盘 B**：{len(b)} 笔，合计 ${tot:+.0f}")
        lines += trade_lines(b)
        diff = [(x, y) for x in b for y in s if x["ticker"] == y["ticker"] and x["contract_symbol"] == y["contract_symbol"]
                and abs((dt.datetime.fromisoformat(x["entry_time"]) - dt.datetime.fromisoformat(y["entry_time"])).total_seconds()) <= 120
                and x["realized_roi_pct"] != y["realized_roi_pct"]]
        lines.append(f"影子组 S：{len(s)} 笔，合计 ${sum(float(r['realized_pnl']) for r in s):+.0f}；与 B 出场不同 {len(diff)} 笔"
                     + ("：" + "、".join(f"{x['ticker']} B {float(x['realized_roi_pct']):+.1f}% / S {float(y['realized_roi_pct']):+.1f}%" for x, y in diff) if diff else ""))
    else:
        lines.append("**实盘 B**：今天没有平仓交易（或交易明细缺失）")

    ms, series = markers(day)
    if not series:
        lines.append(f"**Flow Pulse**：没有找到 {day} 的脉冲记录（{GEX_DIR}/signals），跳过标记复盘")
    else:
        for m in ms:
            m["f"] = follow(m, series)
        lines.append(f"**Flow Pulse / 微结构 标记之后的 SPX 走势**（今天）：")
        for k in KIND_CN:
            sub = [m for m in ms if m["kind"] == k]
            if sub:
                lines.append(f"• {KIND_CN[k]}：{fmt_stat(summarize(sub))}")
        ign = [m for m in ms if m["kind"] == "ignition"]
        if ign:
            lines.append("  点火逐个：" + "；".join(
                f"{m['time'][:5]} {'看涨' if m['dir'] == 'CALL' else '看跌'} 15 分钟 {'—' if m['f'][15] is None else '%+.1f' % m['f'][15]} 点" for m in ign))

    # 候选：登记日之后累计（样本外）
    lines.append(f"**候选跟踪**（登记日起累计样本外；≥{MIN_SAMPLES} 笔且站得住才提给你，不会自动改）：")
    cache: dict = {}
    for d in fp_days():
        if d > day:
            continue
        mm, ser = markers(d)
        for m in mm:
            m["f"] = follow(m, ser)
        cache[d] = mm
    for c in CANDIDATES:
        since = dt.date.fromisoformat(c["since"])
        pool = [m for d, mm in cache.items() if d >= since for m in mm]
        cand, ref = summarize([m for m in pool if m["kind"] == c["kind"]]), summarize([m for m in pool if m["kind"] == "ignition"])
        n = cand.get("n", 0)
        ready = n >= MIN_SAMPLES and ref.get("n") and cand["hit"] >= ref["hit"]
        head = "🔔 **需要你决定**" if ready else f"进度 {n}/{MIN_SAMPLES}"
        lines.append(f"• {c['title']}｜{head}｜候选 {fmt_stat(cand)}｜对照（正式点火）{fmt_stat(ref)}")
    lines.append("说明：有效 = 标记后 15 分钟 SPX 同向 ≥ 3 点；现价来自 Flow Pulse 每 5 秒记录。单日样本小，只看累计。")
    return "\n".join(lines)


def send_discord(msg: str) -> bool:
    from notify import DiscordNotifier
    n = DiscordNotifier(os.environ.get("DISCORD_WEBHOOK_URL", ""))
    ok, chunk = True, []
    for line in msg.split("\n"):                       # 超过 1900 字拆条
        if sum(len(x) + 1 for x in chunk) + len(line) > 1900 and chunk:
            ok &= bool(n.send("\n".join(chunk)))
            chunk = []
        chunk.append(line)
    if chunk:
        ok &= bool(n.send("\n".join(chunk)))
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="美东日期，默认今天")
    ap.add_argument("--discord", action="store_true", help="发到 DISCORD_WEBHOOK_URL（用户 12/04 定：只发 Discord）")
    a = ap.parse_args(argv)
    if a.day:
        day = dt.date.fromisoformat(a.day)
    else:
        from config import et_now
        day = et_now().date()
    msg = build(day)
    print(msg)
    if a.discord:
        print("discord:", send_discord(msg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
