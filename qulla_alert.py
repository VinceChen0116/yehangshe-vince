"""
qulla_alert.py —— 盘中突破提醒：只盯前一晚的名单，推到 BREAKOUT_SIGNAL_WEBHOOK_URL 的 Discord 频道（不下单）
==================================================================================================
用户 2026-12-29 定。条件来自他早期的 TC2000 "Breakout Scan"（用户给的截图；截图下面可能还有没截到的条件）：
  当天涨 2.5%–7%、现价高于昨天最高价、ADR > 2.5%、成交量 > 10 万股。
另加本项目的一条：必须升破前一晚算好的突破位。没有形态的跟踪股用近 42 天高点代替，并标明"未成形"。

名单 = 前一晚收盘扫描写的 reports/qulla_next.jsonl：临近突破 + 构筑中 + 11 只跟踪股（qulla_scan.py 每晚覆盖）。
行情 = Moomoo stock-quote，一次请求取整张名单；和实盘用的 cur-kline 不是同一个接口。
提醒过的记在 reports/qulla_alerts.jsonl，同一只一天只详细提醒一次，之后只报还在不在突破位上方。

用法：
  python3 qulla_alert.py           # 只打印，不推送、不记录
  python3 qulla_alert.py --push    # 推 Discord 并记录
退出码：0 正常；2 现在不该跑（休市 / 不在盘中 / 没有昨晚的名单）；3 行情不是最新的；4 推送失败（没记录，下次会重新提醒）
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys

import qulla_history as qh
import qulla_setups as qs
import qulla_table as qt
from config import et_datetime, et_now, is_trading_day, prev_trading_day, session_close_hhmm, to_et

ROOT = os.path.dirname(os.path.abspath(__file__))
NEXT, ALERTS = "qulla_next.jsonl", "qulla_alerts.jsonl"      # 都在 reports/ 下，入库（容器回收后还在）
QUOTE = "/api/v1.0/quote/stock-quote"
INDEX = ("US.QQQ", "US.SPY")
MIN_CHG, MAX_CHG = 0.025, 0.07  # [截图] Price Percent Change Today > 2,5 且 < 7
MIN_ADR = 0.025                 # [截图] ADR % 20 days > 2,5
MIN_VOL = 100_000               # [截图] Volume > 100000
MAX_LAG = 300                   # [自定] QQQ 最后成交离现在超过 5 分钟就当成延时行情，不推送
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
            out[x["code"]] = base(x, kind=h.status, level=h.metrics["pivot"], adr=h.metrics["adr"], base_len=h.metrics["base_len"],
                                  next_earnings=x.get("next_earnings"), track=False)
    for w in res["watch"]:
        if w["code"] in out:
            out[w["code"]]["track"] = True
        elif w["metrics"] and "收购" not in w["state"]:
            out[w["code"]] = base(w, kind="track", level=w["metrics"]["high"], adr=w["metrics"]["adr"], base_len=None,
                                  next_earnings=None, track=True, why=w["state"])
    return list(out.values())


# ------------------------------------------------------------------------------------------- 盘中：判断
def check(rows: list[dict], quotes: dict[str, dict], alerted: list[dict], today: str) -> dict:
    """alerts 全部条件满足；partial 升破了突破位但差条件；faded 盘中冲过又跌回；before 今天提醒过的现在怎样；missing 没有今天的报价。"""
    out = {"alerts": [], "partial": [], "faded": [], "before": [], "missing": []}
    seen = {}
    for a in alerted:
        seen.setdefault(a["code"], a)
    for r in rows:
        q = quotes.get(r["code"])
        if not q or q.get("suspension") or q.get("data_date") != today or not q.get("last_price"):
            out["missing"].append(r["code"])
            continue
        p, prev, low, high = (float(q[k]) for k in ("last_price", "prev_close_price", "low_price", "high_price"))
        f = prev / r["ref_close"]
        f = f if abs(f - 1) > 0.02 else 1.0                       # 隔夜拆股 / 合股才调整，分红那点差别不管
        level, vol = r["level"] * f, float(q["volume"])
        x = {**r, "price": p, "chg": p / prev - 1, "level": level, "low": low, "high": high, "vol": vol,
             "vol_pct": vol / (r["vol20"] / f) if r["vol20"] else None, "over": p / level - 1, "stop_width": 1 - low / p}
        if r["code"] in seen:
            out["before"].append({**x, "first": seen[r["code"]]})
            continue
        if p <= level:
            if high > level:
                out["faded"].append(x)
            continue
        miss = []
        if x["chg"] >= MAX_CHG:
            miss.append(f"已涨 {x['chg']:.1%}，太远不追")
        elif x["chg"] <= MIN_CHG:
            miss.append(f"才涨 {x['chg']:.1%}")
        if p <= r["prev_high"] * f:
            miss.append("没过昨天高点")
        if (r["adr"] or 0) <= MIN_ADR:
            miss.append("ADR 太低")
        if vol <= MIN_VOL:
            miss.append(f"量才 {vol / 1e4:.1f} 万股")
        out["partial" if miss else "alerts"].append({**x, "miss": miss})
    for k in ("alerts", "partial", "faded"):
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
    if x["adr"] and x["stop_width"] > x["adr"]:
        out.append("止损太宽，不做")
    return "，".join(out)


def table(res: dict, today: dt.date) -> list[dict]:
    """盘中提醒的表格；什么都没有就返回空。"""
    def row(x, note, cls=""):
        wide = x["adr"] and x["stop_width"] > x["adr"]
        return [x["code"][3:] + ("★" if x["track"] else ""), qt.money(x["price"]), qt.signed(x["chg"]), qt.money(x["level"]),
                (f"{x['over']:+.1%}", "" if x["over"] > 0 else "dim"), f"{x['vol_pct']:.0%}" if x["vol_pct"] else "—",
                (f"{x['stop_width']:.1%}", "warn" if wide else ""), (note, cls)]

    def after(x):
        a = x["first"]
        st, cls = (("跌破提醒时的当日低点", "down") if x["low"] < a["low"] else ("跌回突破位下方", "warn") if x["price"] <= x["level"] else ("还在突破位上方", "up"))
        return row(x, f"{a['time']} 在 {qt.money(a['price'])} 提醒，{st}", cls)
    groups = [(f"🚨 升破突破位（{len(res['alerts'])}）", [row(x, notes(x, today)) for x in res["alerts"]]),
              ("今天提醒过的", [after(x) for x in res["before"]]),
              ("升破了，但条件不全", [row(x, "，".join(x["miss"]), "dim") for x in res["partial"]]),
              ("盘中冲过，又跌回", [row(x, f"最高到 {qt.money(x['high'])}", "dim") for x in res["faded"]])]
    groups = [{"name": n, "rows": r} for n, r in groups if r]
    return [{"title": "盘中突破提醒", "sub": "★ 你的跟踪股；量 = 已成交 ÷ 日均；离低点 = 现价到当日低点，超过 ADR 标橙色",
             "columns": ["代码", "现价", "今天", "突破位", "高出", "量", "离低点", "注意"], "groups": groups}] if groups else []


def message(res: dict, rows: list[dict], index: dict[str, float], now: dt.datetime) -> str:
    """表格上面的两三行字。没有触发也写一句，免得分不清是没有还是没跑。"""
    ok = {"ok": "支持做多", "mixed": "信号不一致，先只观察", "bad": "不支持做多，只观察"}[rows[0]["regime"]]
    n = len(res["alerts"])
    L = [f"🚨 **{now:%m-%d %H:%M} ET · {f'{n} 只升破突破位' if n else '没有新触发的' if res['before'] else '没有触发的'}**（盯 {len(rows)} 只）",
         f"大盘（昨晚收盘）{ok}；现在 " + "、".join(f"{c[3:]} {v:+.1%}" for c, v in index.items())]
    if res["missing"]:
        L.append("没有今天的报价：" + "、".join(c[3:] for c in res["missing"]))
    return "\n".join(L + ["只是提醒，不是买卖建议"])


# ------------------------------------------------------------------------------------------- 取数和推送
def fetch(client, codes: list[str]) -> dict[str, dict]:
    r = client.post(QUOTE, {"code_list": codes})
    return {q["code"]: q for q in (r.get("data") or {}).get("quote_list") or []}


def stale(quotes: dict[str, dict], now: dt.datetime) -> str | None:
    """行情不是现在的就说明原因。用成交最密的 QQQ 判断。"""
    q = quotes.get("US.QQQ")
    if not q or q.get("data_date") != f"{now.date()}":
        return f"QQQ 的行情还是 {q.get('data_date') if q else '空的'}，不是今天的"
    lag = now.timestamp() - float(q["data_time"]) / 1000
    return f"行情延时 {lag / 60:.0f} 分钟（最后成交 {to_et(dt.datetime.fromtimestamp(float(q['data_time']) / 1000, dt.timezone.utc)):%H:%M:%S} ET）" if lag > MAX_LAG else None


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
    quotes = fetch(client, [*INDEX, *(r["code"] for r in rows)])
    if why := stale(quotes, now):
        return 3, why
    path, today = os.path.join(out_dir, ALERTS), int(f"{day:%Y%m%d}")
    log = qh.load(path)
    res = check(rows, quotes, [a for a in log if a["day"] == today], f"{day}")
    index = {c: float(quotes[c]["last_price"]) / float(quotes[c]["prev_close_price"]) - 1 for c in INDEX if c in quotes}
    note, tables = message(res, rows, index, now), table(res, day)
    text = "\n\n".join([note, *map(qt.as_text, tables)])
    if send is None:
        return 0, text
    if not send(note, tables):
        return 4, text
    qh.save(path, log + [{"day": today, "time": f"{now:%H:%M}", "code": x["code"], "kind": x["kind"], "base_len": x["base_len"], "track": x["track"],
                          "price": x["price"], "chg": round(x["chg"], 4), "level": round(x["level"], 4), "low": x["low"],
                          "vol_pct": round(x["vol_pct"], 3) if x["vol_pct"] else None} for x in res["alerts"]])
    return 0, text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Qullamaggie 盘中突破提醒（只盯前一晚的名单）")
    ap.add_argument("--push", action="store_true", help=f"推到 {qt.WEBHOOK} 的频道并记录；不加只打印")
    ap.add_argument("--out", default=os.path.join(ROOT, "reports"))
    a = ap.parse_args(argv)
    from moomoo_client import MoomooClient
    code, text = run(MoomooClient(), a.out, et_now(), qt.push if a.push else None)
    print(text)
    print({0: "已推送 Discord" if a.push else "只打印，没推送", 2: "没跑", 3: "行情不是最新的，没推送", 4: "Discord 推送失败"}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
