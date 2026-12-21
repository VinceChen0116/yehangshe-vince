"""
candidates_replay.py —— 补记某个历史交易日 B 账户的候选判定 / 淘汰原因（0 配额，只读本地 Heatmap 存档）
==========================================================================================================
2026-11-30 用户要求：实盘从 12/1 起逐条落盘候选淘汰原因（candidate_log.py）；更早的交易日用本脚本按存档离线补出来。

做法：
  * 标的 = 当天实盘日志里"账户 B 监控 N 只"的名单，去掉日志里 404 移出的标的。
  * Heatmap = archive.py 存档（服务端只保留 3 个交易日，补之前先 python3 archive.py --date D --tickers ...）。
  * 每根快照 T 在 T+5 分钟 + entry_lag 秒判定（与实盘一样晚 5 分钟可用），用与实盘相同的 BaselineJudge。
  * 开仓门槛按当天实盘交易明细复刻：持仓期间不判、平仓后 30 分钟冷却（同底层共享）、同票每天最多 2 笔、15:00 后 / 半日市 12:00 后不开。
  * 只补"判定"，不模拟开平仓；出了信号的条目标出实盘当时是否真的开了。
与实盘的差别：存档只含 7 天内到期 + 下一个周五（实盘快照含全部到期，跨到期共振只看下 2 个到期，影响很小）；
存档的现价是快照里的 spot。

用法：python3 candidates_replay.py --date 2026-11-30 [--summary]
输出：live/candidates_<日期>.jsonl.gz（src = replay）
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import logging
import os
import re
import sys

import baseline as B
from baseline_frames import merged_frames
from candidate_log import CandidateLog, summarize
from config import SystemConfig, same_underlying, session_close_hhmm

log = logging.getLogger("yhs.cand_replay")


def live_universe_from_log(path: str) -> list[str]:
    tickers, removed = [], set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = re.search(r"账户 B 监控 \d+ 只：(.*)$", line)
            if m and not tickers:
                tickers = [t.strip() for t in m.group(1).split(",") if t.strip()]
            m = re.search(r"\] (\S+) 不在 Heatmap 服务范围（404），移出标的池", line) or \
                re.search(r"【阶段1·股价门槛】(\S+) 现价", line)
            if m:
                removed.add(m.group(1))
    return [t for t in tickers if t not in removed]


def live_trades(path: str, day: dt.date) -> list[dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            # 明细里的时间只到分钟（实盘开仓在该分钟的几十秒处）：按该分钟的最后一秒算，免得把开仓那一轮自己挡掉
            en = dt.datetime.fromisoformat(r["entry_time"]) + dt.timedelta(seconds=59)
            ex = dt.datetime.fromisoformat(r["exit_time"]) if r.get("exit_time") else None
            out.append({"ticker": r["ticker"], "entry": en, "exit": ex})
    return out


def gate(trades, ticker: str, at: dt.datetime, cfg) -> str:
    """复刻 BaselineEngine.can_enter（用实盘真实开平仓时刻）。"""
    hm = at.hour * 60 + at.minute
    if hm >= 15 * 60:
        return "15:00 后不开日内单（baseline 尾盘为隔夜模式）"
    from baseline import entry_cutoff
    cut = entry_cutoff(at.date(), cfg, live_history=True)
    if cut and at.strftime("%H:%M") >= cut:
        return f"{cut} 后不开新仓"
    if session_close_hhmm(at.date()) == "13:00" and hm >= 12 * 60:
        return "提前收盘日 12:00 后不开新仓"
    mine = [t for t in trades if t["ticker"] == ticker]
    if any(t["entry"] <= at and (t["exit"] is None or at < t["exit"]) for t in mine):
        return "该标的已有持仓"
    if cfg.max_trades_per_ticker_day and sum(t["entry"] <= at for t in mine) >= cfg.max_trades_per_ticker_day:
        return "该标的当日开仓次数已达上限"
    grp = same_underlying(ticker)
    exits = [t["exit"] for t in trades if t["ticker"] in grp and t["exit"] and t["exit"] <= at]
    if exits and (at - max(exits)).total_seconds() < cfg.reentry_cooldown_min * 60:
        return "平仓冷却期中"
    return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="补记历史交易日 B 候选判定 / 淘汰原因（0 配额）")
    ap.add_argument("--date", required=True)
    ap.add_argument("--entry-lag-s", type=int, default=85, help="快照段结束后多少秒判定（实盘中位数约 84 秒）")
    ap.add_argument("--summary", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S")
    day = dt.date.fromisoformat(a.date)
    cfg = SystemConfig.load(None)
    tickers = live_universe_from_log(os.path.join("logs", f"live_{day.isoformat()}.log"))
    if not tickers:
        log.error("没在 logs/live_%s.log 里找到 B 的监控名单", day)
        return 1
    trades = live_trades(os.path.join("live", f"trades_{day.isoformat()}.csv"), day)
    opened_at = {(t["ticker"], t["entry"].strftime("%H:%M")) for t in trades}   # entry 已 +59 秒，分钟不变
    clog = CandidateLog(day, data_dir=cfg.data_dir, out_dir="live", source="replay", fresh=True)
    judge = B.BaselineJudge(cfg)
    lag = dt.timedelta(minutes=5, seconds=a.entry_lag_s)
    missing = []
    for tk in tickers:
        frames = merged_frames(cfg, day, tk)
        if not frames:
            missing.append(tk)
            continue
        for t, payload in frames.items():
            at = t + lag
            fr, snap, is_new = judge.observe(tk, payload, t, day)
            if fr is None or not is_new:
                continue
            base = {"day": day.isoformat(), "frame": t.strftime("%H:%M"), "at": at.strftime("%H:%M:%S"),
                    "ticker": tk, "spot": fr.spot}
            why = gate(trades, tk, at, cfg)
            if why:
                clog.write({**base, "outcome": "blocked", "why": why})
                continue
            judge.last_reasons.pop(tk, None)
            sig = judge.evaluate(tk, snap, at)
            reasons = list(judge.last_reasons.get(tk) or [])
            if sig is None:
                clog.write({**base, "outcome": "no_signal", "reasons": reasons or ["数据不足（没有可判定的快照）"]})
                continue
            clog.write({**base, "outcome": "signal", "score": round(sig.score, 1), "structure": sig.cand.structure_type,
                        "trigger": sig.cand.trigger, "detail": sig.describe(), "reasons": reasons})
            live = (tk, at.strftime("%H:%M")) in opened_at
            clog.write({**base, "outcome": "opened" if live else "exec_rejected", "score": round(sig.score, 1),
                        "why": sig.cand.structure_type if live else "回放出了信号但实盘当时没开（执行层放弃 / 回放与实盘的快照差异）"})
    out = clog.finish()
    log.info("补记 %s：%d 只标的，%d 条 → %s%s", day, len(tickers) - len(missing), clog.n, out,
             f"；没有存档：{','.join(missing)}" if missing else "")
    if a.summary and out:
        print(summarize(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
