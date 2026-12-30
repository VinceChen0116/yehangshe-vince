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
from config import et_datetime, et_now, is_trading_day, prev_trading_day, session_close_hhmm, to_et

ROOT = os.path.dirname(os.path.abspath(__file__))
NEXT, ALERTS = "qulla_next.jsonl", "qulla_alerts.jsonl"      # 都在 reports/ 下，入库（容器回收后还在）
QUOTE = "/api/v1.0/quote/stock-quote"
WEBHOOK = "BREAKOUT_SIGNAL_WEBHOOK_URL"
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


def shape(x: dict) -> str:
    if x["kind"] == "track":
        return "你的跟踪股，形态未成形，只是过了近 42 天高点"
    if x["kind"] == "building" and x["base_len"] < qs.P.bo_base_min:
        t = f"平台才 {x['base_len']} 天，太短（原文要 2 周以上）"
    else:
        t = f"平台 {x['base_len']} 天" + ("，昨晚离突破位还远" if x["kind"] == "building" else "，昨晚临近突破")
    return t + ("；你的跟踪股" if x["track"] else "")


def warnings(x: dict, today: dt.date) -> list[str]:
    out = []
    if x["adr"] and x["stop_width"] > x["adr"]:
        out.append("止损比 ADR 宽，按原文不做")
    if x["kind"] != "track":                                      # 跟踪股没有合格形态时昨晚不查财报日
        if not x["next_earnings"]:
            out.append("财报日未知，自己查")
        elif 0 <= (n := (dt.date.fromisoformat(x["next_earnings"]) - today).days) <= 7:
            out.append(f"财报约在 {n} 天后，他财报前 3 天内不买")
    return out


def price(x: float) -> str:
    return f"{x:.2f}" if x >= 1 else f"{x:.4f}"


def message(res: dict, rows: list[dict], index: dict[str, float], now: dt.datetime) -> str:
    """Discord 文本。没有触发也写一句，免得分不清是没有还是没跑。"""
    sym = lambda x: x["code"][3:]   # noqa: E731
    L = [f"🚨 **{now:%m-%d %H:%M} ET · 盘中突破提醒**"]
    ok = {"ok": "支持做多", "mixed": "信号不一致，先只观察", "bad": "不支持做多，只观察"}[rows[0]["regime"]]
    L.append(f"大盘（昨晚收盘）：{ok}；现在 " + "、".join(f"{c[3:]} {v:+.1%}" for c, v in index.items()))
    if res["alerts"]:
        L += ["", f"**升破突破位 {len(res['alerts'])} 只**"]
        for x in res["alerts"]:
            vol = f"，量已是日均的 {x['vol_pct']:.0%}" if x["vol_pct"] else ""
            L.append(f"• **{sym(x)}** {price(x['price'])}（{x['chg']:+.1%}），突破位 {price(x['level'])}，高出 {x['over']:.1%}{vol}")
            L.append(f"  {shape(x)}。当日低点 {price(x['low'])}，离现价 {x['stop_width']:.1%}（ADR {x['adr']:.1%}）"
                     + "".join(f"；{w}" for w in warnings(x, now.date())))
    else:
        L += ["", f"名单里 {len(rows)} 只，{'没有新触发的' if res['before'] else '没有触发的'}。"]
    if res["before"]:
        L += ["", "**今天提醒过的**"]
        for x in res["before"]:
            a = x["first"]
            st = "跌破提醒时的当日低点" if x["low"] < a["low"] else "跌回突破位下方" if x["price"] <= x["level"] else "还在突破位上方"
            L.append(f"• {sym(x)} {price(a['price'])} → {price(x['price'])}，{st}（突破位 {price(x['level'])}）")
    if res["partial"]:
        L += ["", "升破了但条件不全：" + "；".join(f"{sym(x)}（{'、'.join(x['miss'])}）" for x in res["partial"])]
    if res["faded"]:
        L += ["", "盘中冲过又跌回：" + "、".join(f"{sym(x)}（突破位 {price(x['level'])}，现价 {price(x['price'])}）" for x in res["faded"])]
    if res["missing"]:
        L += ["", "没有今天的报价：" + "、".join(c[3:] for c in res["missing"])]
    L += ["", "只是提醒，不是买卖建议"]
    return "\n".join(L)


def split(text: str, limit: int = 1900) -> list[str]:
    """按行拆开，Discord 单条上限 2000 字。"""
    out = [""]
    for ln in text.split("\n"):
        ln = ln[:limit]
        if len(out[-1]) + len(ln) + 1 > limit:
            out.append("")
        out[-1] += ("\n" if out[-1] else "") + ln
    return [x for x in out if x.strip()]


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
    """send(文本) → bool；不给就只返回文本，不推送也不记录。"""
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
    text = message(res, rows, index, now)
    if send is None:
        return 0, text
    if not all([send(t) for t in split(text)]):
        return 4, text
    qh.save(path, log + [{"day": today, "time": f"{now:%H:%M}", "code": x["code"], "kind": x["kind"], "base_len": x["base_len"], "track": x["track"],
                          "price": x["price"], "chg": round(x["chg"], 4), "level": round(x["level"], 4), "low": x["low"],
                          "vol_pct": round(x["vol_pct"], 3) if x["vol_pct"] else None} for x in res["alerts"]])
    return 0, text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Qullamaggie 盘中突破提醒（只盯前一晚的名单）")
    ap.add_argument("--push", action="store_true", help=f"推到 {WEBHOOK} 的频道并记录；不加只打印")
    ap.add_argument("--out", default=os.path.join(ROOT, "reports"))
    a = ap.parse_args(argv)
    send = None
    if a.push:
        from notify import DiscordNotifier
        n = DiscordNotifier(os.environ.get(WEBHOOK, ""), username="Qullamaggie 选股")
        send = n.send
    from moomoo_client import MoomooClient
    code, text = run(MoomooClient(), a.out, et_now(), send)
    print(text)
    print({0: "已推送 Discord" if a.push else "只打印，没推送", 2: "没跑", 3: "行情不是最新的，没推送", 4: "Discord 推送失败"}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
