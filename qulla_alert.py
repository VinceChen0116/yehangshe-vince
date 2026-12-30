"""
qulla_alert.py —— 盘中突破提醒：前一晚的名单 + 全市场领涨股，推到 BREAKOUT_SIGNAL_WEBHOOK_URL 的 Discord 频道（不下单）
==================================================================================================
用户 2026-12-29 定。条件来自他早期的 TC2000 "Breakout Scan"（用户给的截图；截图下面可能还有没截到的条件）：
  当天涨 2.5%–7%、现价高于昨天最高价、ADR > 2.5%、成交量 > 10 万股。
第一张表（名单）另加一条：必须升破前一晚算好的突破位。没有形态的跟踪股用近 42 天高点代替，并标明"未成形"。
  又窄又缩量的另有一个更低的"窄区突破位"（用户 2026-12-30 定），升破它也提醒，单独一组；原突破位照旧。
第二张表（全市场，用户 2026-12-30 定）：四个条件 + 领涨股（涨幅前 6%）+ 创近 42 天新高，不在名单里的。
  这些没有合格平台、没有突破位，只用来发现新股票和板块，不是买点；另写一行哪些板块扎堆。

名单 = reports/qulla_next.jsonl：临近突破 + 构筑中 + 11 只跟踪股；领涨股 = reports/qulla_leaders.jsonl：
前一晚从全市场（股价 ≥ $3、日均成交额 ≥ $1000 万）按涨幅排出来的，约 320 只。都由 qulla_scan.py 每晚覆盖。
量比 = 今天到这一刻的 5 分钟线成交量 ÷ 平时到这一刻的成交量（20 日均量 × qulla_setups.DAY_CURVE），是估计；只标注，不当门槛。
  不能用报价里的成交量：它比 5 分钟线多出盘前等一大块，开盘时就全进来了，2026-12-30 9:50 用它算出来的量比大了一倍左右。
  5 分钟线走 cur-kline，和实盘 Flow Pulse 共用每分钟约 30 次的限额，所以只查名单里触发的，每次最多 MAX_BARS 只，其余写"—"。
  全市场表暂时没有量比：每次把报价成交量记进 reports/qulla_volume.jsonl，收盘再记一次全天的，攒几天就能算出同口径的曲线。
行情 = Moomoo stock-quote，一次最多 400 只；和实盘用的 cur-kline 不是同一个接口。
提醒过的记在 reports/qulla_alerts.jsonl（全市场表的 kind = market），同一只一天只当新的报一次。

用法：
  python3 qulla_alert.py           # 只打印，不推送、不记录
  python3 qulla_alert.py --push    # 推 Discord 并记录
退出码：0 正常；2 现在不该跑（休市 / 不在盘中 / 没有昨晚的名单）；3 行情不是最新的；4 推送失败（没记录，下次会重新提醒）
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import logging
import os
import re
import sys
import time

import qulla_history as qh
import qulla_setups as qs
import qulla_table as qt
from config import et_datetime, et_now, is_trading_day, prev_trading_day, session_close_hhmm, to_et
from moomoo_client import MoomooError

log = logging.getLogger("qulla")
ROOT = os.path.dirname(os.path.abspath(__file__))
NEXT, LEADERS, ALERTS, VOLUME = "qulla_next.jsonl", "qulla_leaders.jsonl", "qulla_alerts.jsonl", "qulla_volume.jsonl"   # 都在 reports/ 下，入库（容器回收后还在）
QUOTE = "/api/v1.0/quote/stock-quote"
INDEX = ("US.QQQ", "US.SPY")
MIN_CHG, MAX_CHG = 0.025, 0.07  # [截图] Price Percent Change Today > 2,5 且 < 7
MIN_ADR = 0.025                 # [截图] ADR % 20 days > 2,5
MIN_VOL = 100_000               # [截图] Volume > 100000
MAX_LAG = 300                   # [自定] QQQ 最后成交离现在超过 5 分钟就当成延时行情，不推送
MARKET_ROWS = 15                # [自定] 全市场表最多列几只，其余只写代码
MAX_BARS = 10                   # [自定] 每次最多查几只的 5 分钟线（和实盘共用限额）
VOLUME_DAYS = 10                # [自定] 成交量记录保留几个交易日
CROWD_MIN = 3                   # [自定] 同一板块至少几只才算扎堆（和 qulla_scan 一致）
KIND_ORDER = {"ready": 0, "building": 1, "track": 2}


# ------------------------------------------------------------------------------------------- 前一晚：写名单
def next_rows(res: dict, regime_state: str) -> list[dict]:
    """收盘扫描结果 → 第二天要盯的名单。已突破的不再盯；跟踪股没有合格平台时用近 42 天高点。"""
    def base(x, **kw):
        b = x["bars"]
        return {"day": res["data_day"], "regime": regime_state, "code": x["code"], "name": x["name"], **kw, "prev_high": b[-1].h,
                "ref_close": b[-1].c, "vol20": round(sum(y.v for y in b[-20:]) / len(b[-20:]))}
    out = {}
    for x in res["picks"]:
        h = x["hit"]
        if h.setup == "breakout" and h.status in ("ready", "building"):
            out[x["code"]] = base(x, kind=h.status, level=h.metrics["pivot"], narrow=h.metrics.get("narrow"), adr=h.metrics["adr"], base_len=h.metrics["base_len"],
                                  next_earnings=x.get("next_earnings"), track=False)
    for w in res["watch"]:
        if w["code"] in out:
            out[w["code"]]["track"] = True
        elif w["metrics"] and "收购" not in w["state"]:
            out[w["code"]] = base(w, kind="track", level=w["metrics"]["high"], adr=w["metrics"]["adr"], base_len=None,
                                  next_earnings=None, track=True, why=w["state"])
    return list(out.values())


def leader_rows(res: dict) -> list[dict]:
    """收盘扫描结果 → 全市场领涨股。why = 昨晚没进名单的原因；在名单里的为空，只用来数板块。"""
    out = []
    for x in res["leaders"]:
        b = x["bars"]
        out.append({"day": res["data_day"], "code": x["code"], "adr": round(qs.adr(b) or 0, 4), "prev_high": b[-1].h, "ref_close": b[-1].c,
                    "level": max(y.h for y in b[-qs.P.bo_base_max:]), "vol20": round(sum(y.v for y in b[-20:]) / len(b[-20:])),
                    "rank": round(x["rank"], 2), "theme": x["theme"], "why": x["why"]})
    return sorted(out, key=lambda r: r["rank"])


# ------------------------------------------------------------------------------------------- 盘中：判断
def measure(r: dict, q: dict | None, today: str) -> dict | None:
    """一只股票现在的样子；没有今天的报价返回 None。miss = 四个扫描条件里差哪些。rvol 由 add_ratio 另外填。"""
    if not q or q.get("suspension") or q.get("data_date") != today or not q.get("last_price"):
        return None
    p, prev, low, high = (float(q[k]) for k in ("last_price", "prev_close_price", "low_price", "high_price"))
    f = prev / r["ref_close"]
    f = f if abs(f - 1) > 0.02 else 1.0                           # 隔夜拆股 / 合股才调整，分红那点差别不管
    level, vol, chg, miss = r["level"] * f, float(q["volume"]), p / prev - 1, []
    if chg >= MAX_CHG:
        miss.append(f"已涨 {chg:.1%}，太远不追")
    elif chg <= MIN_CHG:
        miss.append(f"才涨 {chg:.1%}")
    if p <= r["prev_high"] * f:
        miss.append("没过昨天高点")
    if (r["adr"] or 0) <= MIN_ADR:
        miss.append("ADR 太低")
    if vol <= MIN_VOL:
        miss.append(f"量才 {vol / 1e4:.1f} 万股")
    return {**r, "price": p, "chg": chg, "level": level, "low": low, "high": high, "vol": vol, "miss": miss,
            "rvol": None, "vol20": r["vol20"] / f, "narrow": r["narrow"] * f if r.get("narrow") else None, "over": p / level - 1, "stop_width": 1 - low / p}


def market(leaders: list[dict], quotes: dict[str, dict], alerted: list[dict], today: str, listed: set[str]) -> dict:
    """全市场表。hits 不在名单里、四个条件满足、又创近 42 天新高的，新的在前、再按涨幅排名；crowd 板块扎堆（四个条件满足的全部领涨股，含名单里的）。"""
    seen = {a["code"]: a["time"] for a in reversed(alerted) if a.get("kind") == "market"}
    hits, themes, missing = [], collections.defaultdict(list), 0
    for r in leaders:
        x = measure(r, quotes.get(r["code"]), today)
        if x is None:
            missing += 1
        elif not x["miss"]:
            if r["theme"]:
                themes[r["theme"]].append(r["code"][3:])
            if r["code"] not in listed and x["over"] > 0:
                hits.append({**x, "seen": seen.get(r["code"])})
    hits.sort(key=lambda x: (x["seen"] is not None, x["rank"]))
    return {"hits": hits, "missing": missing, "n": len(leaders),
            "crowd": sorted(((t, c) for t, c in themes.items() if len(c) >= CROWD_MIN), key=lambda x: -len(x[1]))}


def check(rows: list[dict], quotes: dict[str, dict], alerted: list[dict], today: str) -> dict:
    """alerts 全部条件满足；narrow 还没到原突破位、但升破了窄区突破位且条件满足（narrow_partial 条件不全）；partial 升破了突破位但差条件；faded 盘中冲过又跌回；before 今天提醒过的现在怎样；missing 没有今天的报价。"""
    out = {"alerts": [], "narrow": [], "partial": [], "narrow_partial": [], "faded": [], "before": [], "missing": []}
    seen, seen_narrow = {}, {}
    for a in alerted:
        (seen_narrow if a.get("kind") == "narrow" else seen).setdefault(a["code"], a)
    at_narrow = lambda x: {**x, "level": x["narrow"], "over": x["price"] / x["narrow"] - 1, "main": x["level"]}   # noqa: E731
    for r in rows:
        x = measure(r, quotes.get(r["code"]), today)
        if x is None:
            out["missing"].append(r["code"])
        elif r["code"] in seen:
            out["before"].append({**x, "first": seen[r["code"]]})
        elif x["over"] > 0 and not x["miss"]:
            out["alerts"].append(x)
        elif r["code"] in seen_narrow and x["narrow"]:
            out["before"].append({**at_narrow(x), "first": seen_narrow[r["code"]]})
        elif x["over"] > 0:
            out["partial"].append(x)
        elif x["high"] > x["level"]:                              # 冲过原突破位又跌回的不再当窄区突破
            out["faded"].append(x)
        elif x["narrow"] and x["price"] > x["narrow"]:
            out["narrow_partial" if x["miss"] else "narrow"].append(at_narrow(x))
    for k in ("alerts", "narrow", "partial", "narrow_partial", "faded"):
        out[k].sort(key=lambda x: (KIND_ORDER[x["kind"]], -(x["base_len"] or 0), -x["chg"]))
    return out


def notes(x: dict, today: dt.date) -> str:
    """表格最后一列：形态和要注意的事，尽量短。"""
    if x["kind"] == "track":
        out = ["未成形，只是过了近 42 天高点"]                     # 没有合格形态的昨晚不查财报日，这里也不提
    else:
        short = x["kind"] == "building" and x["base_len"] < qs.P.bo_base_min
        out = [f"平台太短（{x['base_len']} 天）" if short else f"平台 {x['base_len']} 天"]
        if not x["next_earnings"]:
            out.append("财报日未知")
        elif 0 <= (n := (dt.date.fromisoformat(x["next_earnings"]) - today).days) <= 7:
            out.append(f"财报约 {n} 天后")
    if x.get("main"):
        out.insert(0, f"原突破位 {qt.money(x['main'])}")
    if x["rvol"] is not None and x["rvol"] < 1:
        out.append("没放量")
    if x["adr"] and x["stop_width"] > x["adr"]:
        out.append("止损太宽，不做")
    return "，".join(out)


def ratio(x: dict) -> tuple[str, str]:
    r = x["rvol"]
    return ("—", "dim") if r is None else (f"{r:.1f}", "up" if r >= qs.P.bo_vol_up else "dim" if r < 1 else "")


def table(res: dict, today: dt.date) -> list[dict]:
    """盘中提醒的表格；什么都没有就返回空。"""
    def row(x, note, cls=""):
        wide = x["adr"] and x["stop_width"] > x["adr"]
        return [x["code"][3:] + ("★" if x["track"] else ""), qt.money(x["price"]), qt.signed(x["chg"]), qt.money(x["level"]),
                (f"{x['over']:+.1%}", "" if x["over"] > 0 else "dim"), ratio(x),
                (f"{x['stop_width']:.1%}", "warn" if wide else ""), (note, cls)]

    def after(x):
        a, where = x["first"], "窄区" if x.get("main") else "突破位"
        st, cls = (("跌破提醒时的当日低点", "down") if x["low"] < a["low"] else (f"跌回{where}下方", "warn") if x["price"] <= x["level"] else (f"还在{where}上方", "up"))
        return row(x, f"{a['time']} 在 {qt.money(a['price'])} 提醒，{st}", cls)
    groups = [(f"🚨 升破突破位（{len(res['alerts'])}）", [row(x, notes(x, today)) for x in res["alerts"]]),
              (f"🔹 升破窄区突破位，还没到原突破位（{len(res['narrow'])}）", [row(x, notes(x, today)) for x in res["narrow"]]),
              ("今天提醒过的", [after(x) for x in res["before"]]),
              ("升破了，但条件不全", [row(x, "，".join(x["miss"]), "dim") for x in res["partial"]]),
              ("升破了窄区，但条件不全", ["；".join(f"{x['code'][3:]}（{'，'.join(x['miss'])}）" for x in res["narrow_partial"])] if res["narrow_partial"] else []),
              ("盘中冲过，又跌回", [row(x, f"最高到 {qt.money(x['high'])}", "dim") for x in res["faded"]])]
    groups = [{"name": n, "rows": r} for n, r in groups if r]
    return [{"title": "盘中突破提醒", "sub": f"★ 你的跟踪股；量比 = 和平时同一时刻比（估计，— 是没查），≥ {qs.P.bo_vol_up:g} 标绿算放量；离低点超过 ADR 标橙",
             "columns": ["代码", "现价", "今天", "突破位", "高出", "量比", "离低点", "注意"], "groups": groups}] if groups else []


def market_table(m: dict) -> list[dict]:
    """全市场表；没有就返回空。"""
    def row(x):
        why = x["why"] or "—"
        return [x["code"][3:], qt.money(x["price"]), qt.signed(x["chg"]), qt.money(x["level"]), f"{x['over']:+.1%}", (re.sub("概念股?$", "", x["theme"])[:5] or "—", "dim"),
                (f"{x['seen']} 报过，{why}", "dim") if x["seen"] else (why, "")]
    show, rest = m["hits"][:MARKET_ROWS], m["hits"][MARKET_ROWS:]
    groups = [(f"创近 42 天新高（{len(m['hits'])}）", [row(x) for x in show] + (["另外：" + "、".join(x["code"][3:] for x in rest)] if rest else [])),
              ("板块扎堆（四个条件都满足的领涨股，含名单里的）", [f"{t} {len(c)} 只：{'、'.join(c)}" for t, c in m["crowd"]])]
    groups = [{"name": n, "rows": r} for n, r in groups if r]
    return [{"title": "全市场扫描", "sub": "昨晚不在名单里的领涨股。没有合格平台和突破位，只用来发现新股票和板块，不是买点",
             "columns": ["代码", "现价", "今天", "前高", "高出", "板块", "昨晚落选原因"], "groups": groups}] if groups else []


def message(res: dict, rows: list[dict], index: dict[str, float], now: dt.datetime, m: dict | None = None) -> str:
    """表格上面的两三行字。没有触发也写一句，免得分不清是没有还是没跑。"""
    ok = {"ok": "支持做多", "mixed": "信号不一致，先只观察", "bad": "不支持做多，只观察"}[rows[0]["regime"]]
    hit = [f" {len(res[k])} 只升破{t}" for k, t in (("alerts", "突破位"), ("narrow", "窄区突破位")) if res[k]]
    L = [f"🚨 **{now:%m-%d %H:%M} ET · 名单里{'、'.join(hit) if hit else '没有新触发的' if res['before'] else '没有触发的'}**（盯 {len(rows)} 只）",
         f"全市场：{len(m['hits'])} 只领涨股创新高，其中新出现 {sum(not x['seen'] for x in m['hits'])} 只（扫 {m['n']} 只领涨股）" if m else "全市场：没有昨晚的领涨股数据，这次没扫",
         f"大盘（昨晚收盘）{ok}；现在 " + "、".join(f"{c[3:]} {v:+.1%}" for c, v in index.items())]
    if res["missing"]:
        L.append("没有今天的报价：" + "、".join(c[3:] for c in res["missing"]))
    if m and m["missing"]:
        L.append(f"领涨股里 {m['missing']} 只没有今天的报价")
    return "\n".join(L + ["只是提醒，不是买卖建议"])


# ------------------------------------------------------------------------------------------- 取数和推送
def fetch(client, codes: list[str]) -> dict[str, dict]:
    """接口一次最多 400 只。"""
    codes, out = list(dict.fromkeys(codes)), {}
    for i in range(0, len(codes), 400):
        r = client.post(QUOTE, {"code_list": codes[i:i + 400]})
        out.update((q["code"], q) for q in (r.get("data") or {}).get("quote_list") or [])
    return out


def stale(quotes: dict[str, dict], now: dt.datetime) -> str | None:
    """行情不是现在的就说明原因。用成交最密的 QQQ 判断。"""
    q = quotes.get("US.QQQ")
    if not q or q.get("data_date") != f"{now.date()}":
        return f"QQQ 的行情还是 {q.get('data_date') if q else '空的'}，不是今天的"
    lag = now.timestamp() - float(q["data_time"]) / 1000
    return f"行情延时 {lag / 60:.0f} 分钟（最后成交 {to_et(dt.datetime.fromtimestamp(float(q['data_time']) / 1000, dt.timezone.utc)):%H:%M:%S} ET）" if lag > MAX_LAG else None


def bar_ratio(ks: list[dict], vol20: float, now: dt.datetime) -> float | None:
    """今天已经走完的 5 分钟线 → 量比；最后一根离现在超过 10 分钟就不算。ks 的 time_key 是每根的结束时刻（毫秒）。"""
    start = et_datetime(now.date(), "09:30").timestamp()
    ks = [(float(k["time_key"]) / 1000, float(k["volume"])) for k in ks]
    ks = [(t, v) for t, v in ks if start < t <= now.timestamp()]
    if not ks or not vol20 or now.timestamp() - (end := max(t for t, _ in ks)) > 600:
        return None
    share = qs.day_share((end - start) / 60)
    return sum(v for _, v in ks) / (vol20 * share) if share else None


def add_ratio(client, res: dict, now: dt.datetime, sleep=time.sleep) -> None:
    """给名单里触发的填 rvol：新触发的优先，然后是提醒过的、条件不全的。取不到就空着，不影响推送。"""
    if session_close_hhmm(now.date()) != "16:00":                 # 半日市没有对照曲线
        return
    for i, x in enumerate([x for k in ("alerts", "narrow", "before", "partial") for x in res[k]][:MAX_BARS]):
        if i:
            sleep(1)
        try:
            x["rvol"] = bar_ratio(client.cur_kline(x["code"], num=80, ktype=6, autype=1), x["vol20"], now)
        except (MoomooError, OSError, ValueError, KeyError) as e:
            log.warning("%s 5 分钟线取不到，量比空着：%s", x["code"], e)


def save_volume(out_dir: str, day: int, when: str, quotes: dict[str, dict]) -> None:
    """记一次报价成交量，以后用来算同口径的盘中进度曲线。when = 时刻，收盘那次写 close；同一天同一时刻重跑就覆盖。"""
    path, iso = os.path.join(out_dir, VOLUME), f"{day // 10000}-{day // 100 % 100:02d}-{day % 100:02d}"
    rows = [r for r in qh.load(path) if (r["day"], r["time"]) != (day, when)]
    rows.append({"day": day, "time": when, "vol": {c: int(q["volume"]) for c, q in sorted(quotes.items()) if q.get("data_date") == iso}})
    keep = sorted({r["day"] for r in rows})[-VOLUME_DAYS:]
    qh.save(path, sorted((r for r in rows if r["day"] in keep), key=lambda r: (r["day"], r["time"])))


def close_volume(client, out_dir: str, day: int) -> None:
    """收盘后把当天盘中记过的那些股票的全天成交量补上；当天盘中没记过就不用补。"""
    codes = {c for r in qh.load(os.path.join(out_dir, VOLUME)) if r["day"] == day and r["time"] != "close" for c in r["vol"]}
    if codes:
        save_volume(out_dir, day, "close", fetch(client, sorted(codes)))


def run(client, out_dir: str, now: dt.datetime, send=None) -> tuple[int, str]:
    """send(说明, 表格) → bool；不给就只返回文字版，不推送也不记录。"""
    day = now.date()
    if not is_trading_day(day):
        return 2, "今天休市，不跑"
    if not et_datetime(day, "09:35") <= now < et_datetime(day, session_close_hhmm(day)):
        return 2, f"现在 {now:%H:%M} ET，不在 09:35 到收盘之间，不跑"
    rows, want = qh.load(os.path.join(out_dir, NEXT)), int(f"{prev_trading_day(day):%Y%m%d}")
    if not rows or rows[0]["day"] != want:
        return 2, f"没有 {want} 收盘的名单（现有 {rows[0]['day'] if rows else '空'}），不拿旧名单充数"
    leaders = [r for r in qh.load(os.path.join(out_dir, LEADERS)) if r["day"] == want]
    quotes = fetch(client, [*INDEX, *(r["code"] for r in rows), *(r["code"] for r in leaders)])
    if why := stale(quotes, now):
        return 3, why
    path, today = os.path.join(out_dir, ALERTS), int(f"{day:%Y%m%d}")
    past = qh.load(path)
    alerted = [a for a in past if a["day"] == today]
    res = check(rows, quotes, alerted, f"{day}")
    add_ratio(client, res, now)
    m = market(leaders, quotes, alerted, f"{day}", {r["code"] for r in rows}) if leaders else None
    index = {c: float(quotes[c]["last_price"]) / float(quotes[c]["prev_close_price"]) - 1 for c in INDEX if c in quotes}
    note, tables = message(res, rows, index, now, m), table(res, day) + (market_table(m) if m else [])
    text = "\n\n".join([note, *map(qt.as_text, tables)])
    if send is None:
        return 0, text
    if not send(note, tables):
        return 4, text
    new = res["alerts"] + [{**x, "kind": "narrow"} for x in res["narrow"]] + [{**x, "kind": "market", "base_len": None, "track": False} for x in (m["hits"] if m else []) if not x["seen"]]
    qh.save(path, past + [{"day": today, "time": f"{now:%H:%M}", "code": x["code"], "kind": x["kind"], "base_len": x["base_len"], "track": x["track"],
                          "price": x["price"], "chg": round(x["chg"], 4), "level": round(x["level"], 4), "low": x["low"],
                          "rvol": round(x["rvol"], 2) if x["rvol"] is not None else None} for x in new])
    save_volume(out_dir, today, f"{now:%H:%M}", quotes)
    return 0, text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Qullamaggie 盘中突破提醒（前一晚的名单 + 全市场领涨股）")
    ap.add_argument("--push", action="store_true", help=f"推到 {qt.WEBHOOK} 的频道并记录；不加只打印")
    ap.add_argument("--out", default=os.path.join(ROOT, "reports"))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    from moomoo_client import MoomooClient
    code, text = run(MoomooClient(), a.out, et_now(), qt.push if a.push else None)
    print(text)
    print({0: "已推送 Discord" if a.push else "只打印，没推送", 2: "没跑", 3: "行情不是最新的，没推送", 4: "Discord 推送失败"}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
