"""
qulla_history.py —— 选股名单的留底和后续表现（qulla_scan.py 调用；不下单，也不是回测）
====================================================================================
名单在开盘前就写进 reports/qulla_history.jsonl，之后只用名单日以后的行情去量它，所以全部是样本外。
量法照他文章里的打法（2021-01-08《3 TIMELESS setups》）：
  突破  只量"临近触发"：名单给下一个交易日用，那天没突破就作废（第二天还在名单里会重新算一条）。
        进场 = 升破 max(突破位, 开盘第一根 5 分钟高点)；止损 = 进场时的当日低点，宽于 1×ADR 的按原文不做。
  窄区  形态合格（临近触发或构筑中）又有窄区突破位的，用同样的办法单独量，和上面的突破互不影响（用户 2026-12-30 定）。
  EP    只量盘前名单里查得到消息的。进场 = 升破开盘第一根 5 分钟高点；止损 = 进场时的当日低点（原文没给 EP 的宽度上限）。
  离场  碰到止损，或进场次日起第一次收盘跌破 10 日线。
进场那一刻的量比也记下来，放量和没放量分开统计；不当门槛。
没算进去的：原文的"3–5 天后卖 1/3–1/2 并把止损移到成本价"（是个范围，没有唯一做法）、手续费、滑点。
"""
from __future__ import annotations

import collections
import json
import os

from qulla_setups import P, Bar, day_share, sma

HISTORY, TRADES = "qulla_history.jsonl", "qulla_trades.jsonl"      # 都在 reports/ 下，入库
RANK_SPLIT = 2.0                # [用户 2026-12-29 定] 初筛从涨幅前 2% 放宽到前 6%，两段分开统计；没记排名的是放宽前的名单
MIN_SAMPLE = 30                 # [自定] 了结不到这么多笔就写明"还不能下结论"
RESULT_CN = {"no_trigger": "没突破", "small_gap": "开盘跳空不到 10%", "wide": "止损太宽，不做", "held": "已在跟踪中",
             "no_data": "行情没拿到", "trade": "进场"}
KIND_CN = {"breakout": "突破", "narrow": "窄区突破", "ep": "盘前 EP"}


def load(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


def save(path: str, rows: list[dict]) -> None:
    with open(path + ".tmp", "w") as f:
        f.writelines(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)
    os.replace(path + ".tmp", path)


def record(rows: list[dict], path: str) -> list[dict]:
    """写入一天的名单；同一天同一类（close / premarket）重跑就覆盖，不重复。返回全部历史。"""
    keys = {(r["day"], r["src"]) for r in rows}
    out = [r for r in load(path) if (r["day"], r["src"]) not in keys] + rows
    out.sort(key=lambda r: (r["day"], r["src"]))
    save(path, out)
    return out


def close_rows(res: dict) -> list[dict]:
    """收盘名单 → 留底。所有形态都记，方便以后换别的量法；现在只量"临近触发"。"""
    out = []
    for x in res["picks"]:
        h, m = x["hit"], x["hit"].metrics
        out.append({"day": res["data_day"], "src": "close", "code": x["code"], "setup": h.setup, "status": h.status, "score": h.score,
                    "ref_day": res["data_day"], "ref_close": x["bars"][-1].c, "adr": m.get("adr"), "level": m.get("pivot"),
                    "narrow": m.get("narrow"), "base_len": m.get("base_len"),
                    "rank": round(min(x["leader"].values()), 2) if x.get("leader") else None,
                    "rs": x.get("rs"), "theme": x.get("theme", ""), "chg1": x.get("chg1"), "next_earnings": x.get("next_earnings"),
                    "regime": {s: r["ok"] for s, r in res["regime"].items()}})
    return out


def _factor(row: dict, bars: list[Bar]) -> float | None:
    """名单价是当时的前复权价，拆股 / 分红后日线会整体变，用名单日收盘价对齐。"""
    b = next((b for b in bars if b.date == row["ref_day"]), None)
    return b.c / row["ref_close"] if b else None


def enter(bars5: list[Bar], level: float | None) -> dict | None:
    """当天的 5 分钟线（第一根 = 09:30–09:35）→ {entry, stop, low_after}；没升破返回 None。
    进场那根里先后顺序看不出来，止损用含这一根的当日低点，之后再破才算止损。"""
    if len(bars5) < 2:
        return None
    trig = max(bars5[0].h, level or 0.0)
    for i in range(1, len(bars5)):
        if bars5[i].h > trig:
            return {"entry": max(trig, bars5[i].o), "stop": min(b.l for b in bars5[:i + 1]),
                    "vol": sum(b.v for b in bars5[:i + 1]), "minute": (i + 1) * 5, "low_after": min((b.l for b in bars5[i + 1:]), default=None)}
    return None


def follow(t: dict, bars: list[Bar], f: float) -> dict:
    """进场之后按日线走：碰止损 / 收盘跌破 10 日线离场，否则按最新收盘记浮动。价格都存成名单当时的口径。"""
    entry, stop = t["entry"] * f, t["stop"] * f
    closes = [b.c for b in bars]
    t = {**t, "status": "open", "exit_day": None, "why": ""}

    def out(price: float, day: int, why: str = "") -> dict:
        t.update(last=round(price / f, 4), last_day=day, pct=round(price / entry - 1, 4), r=round((price - entry) / (entry - stop), 2))
        if why:
            t.update(status="closed", exit_day=day, why=why)
        return t
    if t["low_after"] is not None and t["low_after"] <= t["stop"]:
        return out(stop, t["trade_day"], "当天就碰到止损")
    for i, b in enumerate(bars):
        if b.date <= t["trade_day"]:
            continue
        if b.l <= stop:
            return out(min(stop, b.o), b.date, "碰到止损")
        s10 = sma(closes, 10, i + 1)
        if s10 is not None and b.c < s10:
            return out(b.c, b.date, "收盘跌破 10 日线")
    return out(bars[-1].c, bars[-1].date)


def evaluate(history: list[dict], trades: list[dict], daily, intraday, data_day: int, min_gap: float = 0.10) -> list[dict]:
    """把还没有结果的名单和还没了结的单子往前推到 data_day。
    daily(code) → 日线；intraday(code, day) → 那天的 5 分钟线（拿不到返回 []）。已有定论的不再取数。"""
    done = {(t["kind"], t["code"], t["day"]): t for t in trades}
    out = []
    bo = [r for r in history if r["src"] == "close" and r["setup"] == "breakout"]
    rows = [("breakout", r) for r in bo if r["status"] == "ready"] + [("ep", r) for r in history if r["src"] == "premarket" and r["worth"]]
    rows += [("narrow", {**r, "level": r["narrow"]}) for r in bo if r.get("narrow") and r["status"] in ("ready", "building")]
    for kind, r in sorted(rows, key=lambda x: (x[1]["day"], x[0], x[1]["code"])):
        t = done.get((kind, r["code"], r["day"]))
        if t and (t["result"] not in ("trade", "no_data") or t.get("status") == "closed"):
            out.append(t)
            continue
        bars = [b for b in daily(r["code"]) if b.date <= data_day]
        f = _factor(r, bars)
        if f is None:
            out += [t] if t else []
            continue
        if t and t["result"] == "trade":
            out.append(follow(t, bars, f))
            continue
        i = next((i for i, b in enumerate(bars) if (b.date == r["day"] if kind == "ep" else b.date > r["day"])), None)
        if i is None:                                            # 下一个交易日还没到 / 当天没有成交
            continue
        day, b = bars[i].date, bars[i]
        base = {"kind": kind, "code": r["code"], "day": r["day"], "trade_day": day, "adr": r["adr"], "level": r["level"],
                "rank": r.get("rank"), "rs": r.get("rs"), "theme": r.get("theme", ""), "regime": r.get("regime")}
        if any(p["code"] == r["code"] and (p["kind"] == "narrow") == (kind == "narrow") and p["result"] == "trade" and p["trade_day"] <= day <= (p["exit_day"] or data_day) for p in out):
            out.append({**base, "result": "held"})
            continue
        if kind != "ep" and b.h <= r["level"] * f:
            out.append({**base, "result": "no_trigger"})
            continue
        if kind == "ep" and b.o / bars[i - 1].c - 1 < min_gap:
            out.append({**base, "result": "small_gap"})
            continue
        b5 = intraday(r["code"], day)
        if not b5:                                               # 宁可空着也不用日线估
            out.append({**base, "result": "no_data"})
            continue
        e = enter(b5, r["level"] * f if r["level"] else None)
        if e is None:
            out.append({**base, "result": "no_trigger"})
            continue
        vol, minute = e.pop("vol"), e.pop("minute")
        v20, share = sum(x.v for x in bars[max(0, i - 20):i]) / min(i, 20) if i else 0, day_share(minute)
        base["rvol"] = round(vol / (v20 * share), 2) if v20 and share and len(b5) == 78 else None      # 半日市没有对照曲线
        e = {k: v and v / f for k, v in e.items()}
        width = 1 - e["stop"] / e["entry"]
        base.update({k: v and round(v, 4) for k, v in e.items()}, width=round(width, 4))
        if width <= 0 or (kind != "ep" and width > r["adr"]):
            out.append({**base, "result": "wide" if width > 0 else "no_data"})
            continue
        out.append(follow({**base, "result": "trade"}, bars, f))
    return out


def summary(trades: list[dict]) -> dict[str, dict]:
    out = {}
    for kind in KIND_CN:
        ts = [t for t in trades if t["kind"] == kind]
        if not ts:
            continue
        n = collections.Counter(t["result"] for t in ts)
        closed = [t for t in ts if t["result"] == "trade" and t["status"] == "closed"]
        out[kind] = {"listed": len(ts) - n["held"], "entered": n["trade"], "wide": n["wide"], "no_trigger": n["no_trigger"],
                     "small_gap": n["small_gap"], "no_data": n["no_data"], "closed": len(closed), "open": n["trade"] - len(closed),
                     "wins": sum(t["r"] > 0 for t in closed), "avg_r": sum(t["r"] for t in closed) / len(closed) if closed else None}
    return out


def summary_text(trades: list[dict]) -> list[str]:
    """总计；突破再按涨幅排名分两段，用来看放宽到前 6% 之后多出来的那些值不值得留。"""
    out = _lines(trades)
    bo = [t for t in trades if t["kind"] == "breakout"]
    wide = [t for t in bo if (t.get("rank") or 0) > RANK_SPLIT]
    if wide:
        for name, ts in ((f"前 {RANK_SPLIT:g}%", [t for t in bo if t not in wide]), (f"{RANK_SPLIT:g}% 以外", wide)):
            out += [x.replace(KIND_CN["breakout"], f"其中涨幅排名{name}", 1) for x in _lines(ts)]
    for kind in ("breakout", "narrow"):                         # 同一只可以两边都进场，合在一起会算两次
        ent = [t for t in trades if t["kind"] == kind and t["result"] == "trade" and t.get("rvol") is not None]
        for name, ts in ((f"放量（≥ {P.bo_vol_up:g} 倍）", [t for t in ent if t["rvol"] >= P.bo_vol_up]), ("没放量", [t for t in ent if t["rvol"] < P.bo_vol_up])):
            if ts:
                c = [t for t in ts if t["status"] == "closed"]
                out.append(f"{KIND_CN[kind]}里，进场时{name}：进场 {len(ts)} 笔，已了结 {len(c)} 笔"
                           + (f"，赚钱 {sum(t['r'] > 0 for t in c)} 笔，平均 {sum(t['r'] for t in c) / len(c):+.2f}R" if c else "") + "。")
    return out


def _lines(trades: list[dict]) -> list[str]:
    out = []
    for kind, s in summary(trades).items():
        part = [f"{s['listed']} 次", f"进场 {s['entered']}"]
        part += [f"{RESULT_CN[k]} {s[k]}" for k in ("no_trigger", "small_gap", "wide", "no_data") if s[k]]
        txt = f"{KIND_CN[kind]}：上名单 " + "，".join(part) + f"。已了结 {s['closed']} 笔"
        if s["closed"]:
            txt += f"，赚钱 {s['wins']} 笔，平均 {s['avg_r']:+.2f}R"
        txt += f"，未了结 {s['open']} 笔。"
        if s["closed"] < MIN_SAMPLE:
            txt += f"不到 {MIN_SAMPLE} 笔，还不能下结论。"
        out.append(txt)
    return out
