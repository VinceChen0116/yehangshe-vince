"""
qulla_scan.py —— Qullamaggie 三种形态的美股选股引擎（只选股，不开仓；与日内 GEX 实盘互不影响）
==============================================================================================
流程（形态规则和每个数字的出处见 qulla_setups.py，说明见 docs/QULLA_SCREENER.md）：
  1. 全市场：Moomoo 筛选器一次拉回所有够流动性的美股（价格、市值、1–126 日涨跌、成交额、盈利 / 营收增速）
  2. 初筛：突破 = 1 / 3 / 6 个月涨幅各取前 6%（原文前 1–2%，他直播里的扫描约前 5–10%）；
           EP = 最近几天涨过；抛物线 = 短期暴涨 / 暴跌
  3. 拉候选的日线，逐个过形态检测
  4. 入选的再查财报日、当天新闻、行业；附上 QQQ 回撤时的相对强弱、板块扎堆（只提示，不参与筛选）
  5. 写 reports/qulla_<数据日>.json / .md / .html（html 带 K 线图）
  6. 名单留底，并量前几天名单的后续表现（qulla_history.py）；写好第二天盘中要盯的名单（qulla_alert.py）

用法：
  python3 qulla_scan.py                         # 三种形态全扫（首次约 15 分钟：Moomoo 日线接口每分钟 30 次；当天重跑走缓存）
  python3 qulla_scan.py --setup breakout        # 只找突破；可选 breakout / ep / parabolic，逗号分隔
  python3 qulla_scan.py --tickers NVDA,PLTR     # 查指定股票：符合哪种形态，不符合卡在哪一条
  python3 qulla_scan.py --premarket             # 盘前找 EP：盘前跳空 ≥10% + 新闻，写 reports/qulla_pre_<日期>.md 并留底

收盘后或盘前跑：盘中全市场扫描默认拒绝，因为实盘 Flow Pulse 也用 cur-kline，共用每分钟 30 次的限额。
数据全部来自 Moomoo 行情接口（MOOMOO_APP_KEY / MOOMOO_PRIVATE_KEY），不用夜航社配额。
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import logging
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import qulla_alert as qa
import qulla_history as qh
import qulla_setups as qs
from config import et_datetime, et_now, is_trading_day, prev_trading_day, session_close_hhmm
from moomoo_client import MoomooClient, MoomooError
from qulla_setups import Bar, Hit

log = logging.getLogger("qulla")
ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(ROOT, "yhs_data", "qulla_cache")
WATCHLIST = os.path.join(ROOT, "qulla_watchlist.txt")
SCREEN = "/api/v1.0/quote/stock-screen"

MIN_PRICE = 3.0             # [自定] 太低价的不看
MIN_DOLLAR_VOL = 10e6       # [自定] 20 日日均成交额；他只说过 "too thin" 指的是成交额，没给数字
TOP_PCT = 0.06              # [用户 2026-12-29 定] 1 / 3 / 6 个月涨幅最大的 6%；原文 1–2%，他直播里的扫描约 5–10%。之前是 0.02
RANK_DAYS = (21, 63, 126)   # 1 / 3 / 6 个月（交易日）
CHG_DAYS = (1, 2, 3, 4, 5, 10, 15, 21, 63, 126)
SETUPS = ("breakout", "ep", "parabolic")
NAME_CN = {"breakout": "突破", "ep": "EP 跳空", "parabolic_short": "抛物线做空", "parabolic_long": "抛物线反弹做多"}
STATUS_CN = {"triggered": "已突破", "ready": "临近触发", "building": "构筑中", "new": "当天", "holding": "已发生，守住低点",
             "running": "还在涨，等", "cracked": "刚出现裂缝", "watch": "观察"}
PULLBACK_DAYS, PULLBACK_MIN = 42, 0.03   # [自定] 近两个月里 QQQ 从高到低最大的一段，至少 3% 才拿来比相对强弱
THEMES = (("软件", ("软件",)), ("半导体", ("半导体",)), ("生物医药", ("生物技术", "药品制造商")), ("医疗器械", ("医疗设备",)),
          ("油气", ("油气",)), ("贵金属", ("黄金", "白银", "贵金属")), ("服装鞋帽", ("服装", "鞋类")), ("房地产", ("REITs", "房地产")),
          ("银行", ("银行",)), ("保险", ("保险",)), ("公用事业", ("公用事业", "受监管", "独立电力")))   # [自定] 把 Moomoo 过细的行业并起来
CROWD_MIN = 3               # [自定] 突破类名单里同一板块 ≥ 3 只就提示
STATUS_ORDER = {s: i for i, s in enumerate(("triggered", "ready", "new", "holding", "cracked", "running", "watch", "building"))}


# ------------------------------------------------------------------------------------------- 取数
class Pacer:
    """滑动窗口限速：任意 60 秒内不超过 n 次。
    文档写每 IP 100 次 / 分钟，但 cur-kline 实测每分钟 30 次就返回 −11（2026-12-29），所以按接口各自限 28 次。"""
    def __init__(self, n: int = 28, window: float = 60.0, clock=time.monotonic, sleep=time.sleep):
        self.n, self.window, self.clock, self.sleep = n, window, clock, sleep
        self.t, self.lock = collections.deque(), threading.Lock()

    def wait(self) -> None:
        while True:
            with self.lock:
                now = self.clock()
                while self.t and now - self.t[0] >= self.window:
                    self.t.popleft()
                if len(self.t) < self.n:
                    self.t.append(now)
                    return
                pause = self.window - (now - self.t[0]) + 0.01
            self.sleep(pause)


class Data:
    def __init__(self, client=None, cache_dir: str = CACHE_DIR, now: dt.datetime | None = None):
        self.c = client or MoomooClient(max_retries=6)
        if client is None:
            self.c.sync_clock()
        self.pace = collections.defaultdict(Pacer)      # 每个接口一个
        self.cache_dir = cache_dir
        self.now = now or et_now()
        self.session, self.live = last_session(self.now)

    def get(self, path, params=None):
        self.pace[path.rsplit("/", 1)[-1]].wait()
        return self.c.get(path, params).get("data") or {}

    # ---- 全市场指标
    def universe(self) -> list[dict]:
        cum = lambda name, d: {"cumulative_property": {"name": name, "days": d}}   # noqa: E731
        cols = [("price", {"simple_property": {"name": 2201}}, 1e3), ("mktcap", {"simple_property": {"name": 2301}}, 1e3),
                ("turnover20", cum(3105, 20), 1e3), ("volume20", cum(3104, 20), 1.0),
                ("eps_growth", {"financial_property": {"name": 4102, "term": 10}}, 1e5),
                ("rev_growth", {"financial_property": {"name": 4106, "term": 10}}, 1e5)]
        cols += [(f"chg{d}", cum(3102, d), 1e5) for d in CHG_DAYS]
        query = {"screen_queries": [
            {"simple_field_query": {"simple_field": 1, "screen_value_list": [2]}},
            {"simple_property_query": {"property": {"name": 2201}, "lower": {"value": int(MIN_PRICE * 1e3), "includes": True}}},
            # 注意：筛选器的 20 日成交额是 20 天累计值（period_average 不起作用，2026-12-29 用日线核对过），所以 × 20
            {"cumulative_property_query": {"property": {"name": 3105, "days": 20},
                                           "lower": {"value": int(MIN_DOLLAR_VOL * 20 * 1e3), "includes": True}}}],
            "retrieve_queries": [c[1] for c in cols], "limit": 300,
            "sort": {"simple_property": {"name": 2301}, "direction": 2}}
        rows, key = {}, ""
        while True:
            self.pace["stock-screen"].wait()
            r = self.c.post(SCREEN, {**query, **({"next_key": key} if key else {})})
            for it in (r.get("data") or {}).get("items", []):
                row = {"code": it["code"], "name": it.get("sc_name") or it.get("name") or ""}
                for (k, _, mult), res in zip(cols, it["results"]):
                    v = next(iter(res.values())).get("value")
                    row[k] = float(v) / mult if v not in (None, "") else None
                row["adv"] = (row["turnover20"] or 0) / 20
                for k in ("eps_growth", "rev_growth"):            # 恰好 0 = 接口没有数据，不是零增长
                    row[k] = row[k] or None
                rows[row["code"]] = row
            pg = r.get("pagination") or {}
            key = pg.get("next_key") or ""
            if not pg.get("has_more") or not key:
                break
        if pg.get("total") and len(rows) < 0.98 * pg["total"]:
            log.warning("全市场只取到 %d / %d 只，排名可能不准", len(rows), pg["total"])
        return list(rows.values())

    # ---- 日线（前复权；收盘后按交易日缓存，盘中不缓存）
    def bars(self, code: str, num: int = 210) -> list[Bar]:
        f = os.path.join(self.cache_dir, code.replace("/", "_") + ".json")
        if not self.live and os.path.exists(f):
            with open(f) as fh:
                j = json.load(fh)
            if j.get("session") == str(self.session):
                return [Bar(*x) for x in j["bars"]]
        # 用 cur-kline：history-kline 有"历史额度"（按股票数计，扫 90 来只就 ret_code −12），两个接口日线逐根一致（2026-12-29 核对）
        self.pace["cur-kline"].wait()
        ks = self.c.cur_kline(code, num=num, ktype=2, autype=1)
        out = [Bar(int(k["date"]), *(float(k[f]) for f in ("open_price", "high_price", "low_price", "close_price", "volume")))
               for k in ks if float(k["low_price"]) > 0]
        out.sort(key=lambda b: b.date)
        if not self.live and out:
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(f + ".tmp", "w") as fh:
                json.dump({"session": str(self.session), "bars": out}, fh)
            os.replace(f + ".tmp", f)
        return out

    def bars_many(self, codes: list[str]) -> dict[str, list[Bar]]:
        out, done = {}, 0

        def one(code):
            try:
                return code, self.bars(code)
            except (MoomooError, OSError, ValueError, KeyError) as e:
                log.warning("%s 日线取不到：%s", code, e)
                return code, []
        with ThreadPoolExecutor(6) as ex:
            for code, b in ex.map(one, codes):
                out[code] = b
                done += 1
                if done % 28 == 0:
                    log.info("日线 %d / %d", done, len(codes))
        return out

    # ---- 入选股票的补充信息（失败就留空，不影响选股）
    def earnings_days(self, code: str) -> list[str]:
        """历次财报影响的交易日（盘后公布算次日）。只有已公布的，接口不给下一次的日期。"""
        r = self.get(f"/api/v1.0/quote/{code}/financials/earnings-price-history").get("records") or []
        return sorted({x["trading_day_str"] for x in r if x.get("trading_day_str")})

    def intraday(self, code: str, day: int) -> list[Bar]:
        """day 那天常规时段的 5 分钟线，按时间升序；拿不到返回 []。接口一次最多 370 根，约 4 个完整交易日，漏跑更久就补不回来。"""
        try:
            self.pace["cur-kline"].wait()
            ks = self.c.cur_kline(code, num=370, ktype=6, autype=1)
        except (MoomooError, OSError, ValueError, KeyError) as e:
            log.warning("%s 5 分钟线取不到：%s", code, e)
            return []
        ks = sorted((k for k in ks if int(k["date"]) == day), key=lambda k: int(k["time_key"]))
        first = et_datetime(dt.date(day // 10000, day // 100 % 100, day % 100), "09:35").timestamp() * 1000
        if not ks or int(ks[0]["time_key"]) != first:            # 缺开头就不知道开盘区间高点
            return []
        return [Bar(int(k["date"]), *(float(k[f]) for f in ("open_price", "high_price", "low_price", "close_price", "volume"))) for k in ks]

    def industries(self, codes) -> dict[str, str]:
        """行业很少变，存在缓存目录里；第一次要逐只查。"""
        f = os.path.join(self.cache_dir, "industry.json")
        known = {}
        if os.path.exists(f):
            with open(f) as fh:
                known = json.load(fh)

        def one(code):
            try:
                return code, self.industry(code)
            except (MoomooError, OSError, ValueError, KeyError) as e:
                log.info("%s 行业取不到：%s", code, e)
                return code, ""
        with ThreadPoolExecutor(4) as ex:
            new = {c: n for c, n in ex.map(one, [c for c in codes if c not in known]) if n}
        if new:
            known.update(new)
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(f + ".tmp", "w") as fh:
                json.dump(known, fh, ensure_ascii=False)
            os.replace(f + ".tmp", f)
        return {c: known.get(c, "") for c in codes}

    def industry(self, code: str) -> str:
        r = self.get(f"/api/v1.0/quote/{code}/owner-plate").get("sectors") or []
        junk = ("定投", "碎股", "券商", "可交易", "特供", "列表", "科技股", "新经济", "持仓", "ARK", "昨日")
        names = [(x.get("plate_type"), x.get("plate_sc_name") or "") for x in r]
        return next((n for t, n in names if t == "INDUSTRY"),
                    next((n for _, n in names if n and not any(j in n for j in junk)), ""))

    def names(self, codes: list[str]) -> dict[str, tuple]:
        """{代码: (英文名, 简体名, 繁体名)}。股票池里只有简体名，英文新闻的标题对不上（麦克莫兰铜金 = Freeport-McMoRan）。"""
        try:
            q = qa.fetch(self.c, codes) if codes else {}
        except (MoomooError, OSError, ValueError, KeyError) as e:
            log.info("英文名取不到，只用中文名对新闻：%s", e)
            q = {}
        return {c: tuple(dict.fromkeys(n for k in ("name", "sc_name", "tc_name") if (n := q.get(c, {}).get(k)))) for c in codes}

    def search_news(self, keyword: str, n: int, kind: str = "ALL") -> list[dict]:
        """新闻接口偶尔报 −5（orchestration error），重试两次；还不行就抛出，不能当成"没有新闻"。
        kind="POST" 只要文章和快讯：不限类型时公告会占掉名额，当天的文章反而挤不进来。"""
        for i in range(3):
            try:
                return self.get("/api/v1.0/news/search", {"keyword": keyword, "page_size": n, "news_type": kind}).get("items") or []
            except MoomooError:
                if i == 2:
                    raise
                time.sleep(1 + i)
        return []

    def deal_titles(self, code: str, name: str, day: int) -> list[str]:
        """数据日之前 120 天内、按"代码 / 公司名 + 收购"搜到的标题（前面带日期）。"""
        since = et_datetime(dt.date(day // 10000, day // 100 % 100, day % 100), "00:00").timestamp() - 120 * 86400
        out = []
        for kw in (f"{code.split('.', 1)[-1]} 收购", f"{name} 收购"):
            for x in self.search_news(kw, 20):
                t = float(x.get("publish_time") or 0) / 1000
                if t >= since:
                    out.append(f"{dt.datetime.fromtimestamp(t, dt.timezone.utc):%m-%d} {x.get('title') or ''}")
        return out

    def fresh_news(self, keyword: str, day: int) -> list[dict]:
        """前一日 16:00 – 当日收盘的文章和快讯，新的在前。"""
        d = dt.date(day // 10000, day // 100 % 100, day % 100)
        a = et_datetime(prev_trading_day(d), "16:00").timestamp() * 1000
        z = et_datetime(d, "16:00").timestamp() * 1000
        return [x for x in self.search_news(keyword, 50, "POST")
                if a <= float(x.get("publish_time") or 0) <= z and x.get("news_type") != "NOTICE"]

    def headline(self, code: str, day: int, names=()) -> dict | None:
        """EP 当天前后的新闻标题，给人核实催化剂用。标题里没有这家公司名字或代码的不算它的。"""
        tick = code.split(".", 1)[-1]
        items = [x for x in self.fresh_news(code, day) if mentions(x, tick, names)]
        if all(noise(x) for x in items) and len(tick) >= 3:      # 有些英文标题只写代码，按 US.X 搜不到
            items += [x for x in self.fresh_news(tick, day) if mentions(x, tick, names)]
        if not items:
            return None
        x = min(items, key=lambda i: (noise(i), i.get("news_type") == "FLASH"))
        return {"title": x.get("title", ""), "url": x.get("url", ""), "source": x.get("source", ""), "noise": noise(x)}

    def sector_headline(self, industry: str, codes: list[str], day: int) -> dict | None:
        """整个行业的消息：标题要有行业名，正文要标了 codes 里的股票；标得多的优先，再取最早的。"""
        for kw in dict.fromkeys((industry, theme(industry))):
            items = [(len(tagged(x) & {c.split(".", 1)[-1] for c in codes}), x) for x in self.fresh_news(kw, day)
                     if kw in (x.get("title") or "") and not noise(x)]
            if items := [(n, x) for n, x in items if n]:
                x = min(items, key=lambda i: (-i[0], float(i[1]["publish_time"])))[1]
                return {"title": x.get("title", ""), "url": x.get("url", ""), "source": x.get("source", ""), "noise": False, "sector": industry}
        return None


NOISE = re.compile(r"美股(收盘|盘前|开盘|异动|早报|晚报)|隔夜美股|收评|成交额\s*TOP|期权(聚焦|异动)|盘[前中后]异动|option alert"
                   r"|活动股票|(?:stock|market|premarket|biggest) movers|stock market today"                                  # 行情播报，没说为什么涨
                   r"|here['’]s why|why (?:is|are) .{0,60}(?:stock|shares)|what['’]s going on|on pace for (?:the )?(?:largest|biggest|best)"
                   r"|ex-dividend|除[权權]除息|派股息|配当金"                                                                    # 例行公告，不会让股价跳空
                   r"|insiders?\b.{0,40}\b(?:sell|sells|sold|sales)|\b(?:sell|sells|sold|sales)\b.{0,60}\binsiders?", re.I)


def noise(x: dict) -> bool:
    return bool(NOISE.search(x.get("title") or ""))


def tagged(x: dict) -> set[str]:
    """新闻正文里标了哪些美股，例 {"FCX", "SCCO"}。"""
    return set(re.findall(r'stocksymbol="([A-Z][A-Z.\-]*)\.US"', x.get("content") or ""))


def short_name(name: str) -> str:
    return re.sub(r"(?i)[\s,]+(inc|corp|corporation|ltd|limited|lp|plc|co|holdings?|group|technologies|therapeutics)\.?(?=\s|$)", "", name).strip()


def mentions(x: dict, tick: str, names) -> bool:
    """标题里有没有这家公司：代码或名字。两个字母以内的代码太容易撞词（SA 是很多公司名的后缀），要写成 (SA) / SA.US 才算；
    三个字母以上在英文标题里可以直接写，但正文标了别的股票、没标它的不算；中文标题里的裸代码不算（HBM 多半说的是内存）。"""
    plain = lambda t: "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))   # noqa: E731   全角 → 半角，é → e
    title, t = plain(x.get("title") or ""), re.escape(tick)
    if re.search(rf"[(:]\s*{t}\s*\)|\${t}(?![A-Za-z0-9])|(?<![A-Za-z0-9]){t}\.US(?![A-Za-z0-9])", title):
        return True
    for n in (short_name(plain(n)) for n in names):
        if n.isascii():
            hit = len(n) >= 3 and re.search(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", title, re.I)
            if hit and not hit.group()[0].islower():            # 公司名首字母大写，普通单词不算
                return True
        elif len(n) >= 2 and n in title:
            return True
    return (len(tick) >= 3 and not re.search("[\u3040-\u30ff\u4e00-\u9fff]", title) and bool(re.search(rf"(?<![A-Za-z0-9.]){t}(?![A-Za-z0-9])", title))
            and not (tagged(x) and tick not in tagged(x)))


SECTOR_MIN = 3        # 同一行业一起跳空多少只，才按行业名再搜一次新闻


def unexplained(r: dict) -> bool:
    return not r["catalyst"] and (not r["news"] or r["news"]["noise"])


def fill_sector_news(data: Data, rows: list[dict], day: int) -> None:
    """同一行业 ≥ SECTOR_MIN 只一起跳空，多半是行业消息（例：2026-12-30 美国宣布精炼铜关税，FCX、TGB、IE），按公司搜不到。
    只补给自己没有消息的；接口出错的不补，因为并购也没查到。"""
    by = collections.defaultdict(list)
    for r in rows:
        if r["industry"]:
            by[r["industry"]].append(r)
    for ind, g in by.items():
        need = [r for r in g if unexplained(r) and not r.get("news_error")]
        if len(g) < SECTOR_MIN or not need:
            continue
        try:
            news = data.sector_headline(ind, [r["code"] for r in g], day)
        except (MoomooError, OSError, ValueError, KeyError) as e:
            log.info("%s 行业新闻取不到：%s", ind, e)
            continue
        for r in need if news else []:
            r["news"] = news


def sector_note(r: dict, rows: list[dict]) -> list[str]:
    if not (r["news"] or {}).get("sector"):
        return []
    g = [x["code"].split(".", 1)[-1] for x in rows if x["industry"] == r["industry"]]
    return [f"消息是整个行业的（{r['industry']}，{'、'.join(g)} 一起跳空），是不是直接受益要自己核实"]


def takeover(code: str, name: str, titles: list[str]) -> tuple[str, str] | None:
    """新闻标题里它是不是被收购方：("target", 标题) / 只是提到并购 ("mention", 标题) / None。
    现金收购会让价格钉死，detect 能拦；换股收购的股价跟着收购方走，振幅还在，只能靠新闻（例：2026-11 CrowdStrike 换股收购 ZS）。"""
    tick = re.escape(code.split(".", 1)[-1])
    short = short_name(name)
    who = rf"(?:{re.escape(short)}|{tick}\.US|[(（]{tick}[)）])" if len(short) >= 2 else rf"(?:{tick}\.US|[(（]{tick}[)）])"
    target = re.compile(rf"收购\s*{who}(?![^，。；]{{0,12}}(?:股份|股权|万股))"
                        rf"|(?:to acquire|acquires?|acquiring|acquisition of|to buy|merger of|takeover of)\s+{who}"
                        rf"|{who}[^，。；]{{0,20}}(?:to be acquired|被[^，。；]{{0,20}}收购|私有化)|proposed {who} acquisition", re.I)
    about = re.compile(rf"(?=.*{who})(?=.*(?:merger|takeover|buyout|take.private|并购|合并|私有化|要约))", re.I)
    for kind, pat in (("target", target), ("mention", about)):
        if t := next((t for t in titles if pat.search(t)), None):
            return kind, t
    return None


def last_session(now: dt.datetime) -> tuple[dt.date, bool]:
    """(最近一个有数据的交易日, 是不是盘中)。收盘后 15 分钟内也按盘中算（不缓存）。"""
    d = now.date()
    if not is_trading_day(d) or now < et_datetime(d, "09:30"):
        return prev_trading_day(d), False
    return d, now < et_datetime(d, session_close_hhmm(d)) + dt.timedelta(minutes=15)


# ------------------------------------------------------------------------------------------- 初筛
def rank_leaders(univ: list[dict], top_pct: float = TOP_PCT) -> dict[str, dict[int, float]]:
    """{代码: {21: 0.4, 126: 1.7}} —— 在哪几个窗口进了前 top_pct，数值是排名百分位（越小越强）。"""
    out: dict[str, dict[int, float]] = {}
    for d in RANK_DAYS:
        rows = sorted((r for r in univ if r[f"chg{d}"] is not None), key=lambda r: -r[f"chg{d}"])
        for i, r in enumerate(rows[:max(1, round(len(rows) * top_pct))]):
            out.setdefault(r["code"], {})[d] = (i + 1) / len(rows) * 100
    return out


def daily_changes(r: dict) -> list[float]:
    """由 1–5 日累计涨跌反推最近 5 天每天的涨跌幅，[0] 是最后一天。"""
    lv = [1.0] + [1 + (r[f"chg{d}"] or 0.0) for d in (1, 2, 3, 4, 5)]
    return [b / a - 1 if a else 0.0 for a, b in zip(lv, lv[1:])]


def pick(univ: list[dict], setups=SETUPS, top_pct: float = TOP_PCT) -> dict[str, set]:
    """{代码: {要检测的形态}}。初筛条件都比 qulla_setups 里的真条件松：只为少拉日线，不替它做判断。"""
    want: dict[str, set] = {}
    if "breakout" in setups:
        for c in rank_leaders(univ, top_pct):
            want.setdefault(c, set()).add("breakout")
    for r in univ:
        chg = lambda d: r[f"chg{d}"] if r[f"chg{d}"] is not None else 0.0   # noqa: E731
        day = daily_changes(r)
        if "ep" in setups and max(day[:qs.P.ep_lookback]) >= 0.07:              # 跳空 10% 又没被卖下来，当天收盘不会只涨一点
            want.setdefault(r["code"], set()).add("ep")
        if "parabolic" in setups:
            floor = 0.40 if (r["mktcap"] or 0) >= qs.P.pa_large_cap else 1.20   # 收盘到收盘，比真条件（最低到最高）松
            streak = any(all(x > 0 for x in day[k:k + 3]) for k in range(qs.P.pa_fresh + 1))
            if streak and max(chg(d) for d in (3, 4, 5, 10, 15, 21)) >= floor:
                want.setdefault(r["code"], set()).add("parabolic")
            if min(chg(d) for d in (1, 2, 3, 4, 5, 10)) <= -0.30:
                want.setdefault(r["code"], set()).add("parabolic")
    return want


def detect(bars: list[Bar], row: dict, setups) -> tuple[list[Hit], dict[str, str]]:
    hits, why = [], {}
    checks = []
    if "breakout" in setups:
        checks.append(("breakout", lambda: qs.detect_breakout(bars)))
    if "ep" in setups:
        checks.append(("ep", lambda: qs.detect_ep(bars, eps_growth=row.get("eps_growth"), rev_growth=row.get("rev_growth"))))
    if "parabolic" in setups:
        checks.append(("parabolic_short", lambda: qs.detect_parabolic_short(bars, row.get("mktcap"))))
        checks.append(("parabolic_long", lambda: qs.detect_parabolic_long(bars, row.get("mktcap"))))
    for name, fn in checks:
        h, w = fn()
        if h:
            hits.append(h)
        else:
            why[name] = w
    return hits, why


# ------------------------------------------------------------------------------------------- 主流程
def pullback(bars: list[Bar], days: int = PULLBACK_DAYS, least: float = PULLBACK_MIN) -> dict | None:
    """近 days 天里收盘价从高到低跌得最多的一段 {from, to, chg}；没跌到 least 返回 None。
    出处：直播里说最好的股票是大盘走弱时跌不下去的。"""
    w = bars[-(days + 1):]
    best, hi = (0.0, None, None), w[0]
    for b in w:
        if b.c > hi.c:
            hi = b
        if b.c / hi.c - 1 < best[0]:
            best = (b.c / hi.c - 1, hi.date, b.date)
    return {"from": best[1], "to": best[2], "chg": best[0]} if best[0] <= -least else None


def change_in(bars: list[Bar], seg: dict | None) -> float | None:
    if not seg:
        return None
    c = {b.date: b.c for b in bars}
    return c[seg["to"]] / c[seg["from"]] - 1 if seg["from"] in c and seg["to"] in c else None


def theme(industry: str) -> str:
    return next((t for t, keys in THEMES if any(k in industry for k in keys)), industry)


def crowding(picks: list[dict], leader_ind: dict[str, str]) -> dict:
    """突破类名单里扎堆的板块，和涨幅榜（前 TOP_PCT）里最多的板块。涨幅榜只是数个数，没按板块大小折算。"""
    by = collections.defaultdict(list)
    for x in picks:
        if x["hit"].setup == "breakout" and x.get("theme"):
            by[x["theme"]].append(x["code"][3:])
    lead = collections.Counter(theme(n) for n in leader_ind.values() if n)
    return {"n": sum(x["hit"].setup == "breakout" for x in picks), "n_leaders": len(leader_ind),
            "crowded": sorted(((t, c) for t, c in by.items() if len(c) >= CROWD_MIN), key=lambda x: -len(x[1])),
            "leaders": lead.most_common(5)}


def load_watchlist(path: str = WATCHLIST) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path) as f:
        codes = [ln.split("#", 1)[0].strip().upper() for ln in f]
    return list(dict.fromkeys(f"US.{c}" for c in codes if c))


def state_of(bars: list[Bar], row: dict) -> tuple[str, list[Hit]]:
    """一句话状态：符合哪种形态；都不符合就写突破卡在哪一条。"""
    hits, why = detect(bars, row, SETUPS)
    if hits:
        return "、".join(f"{NAME_CN[h.setup]}·{STATUS_CN[h.status]}" for h in hits), hits
    return f"未成形：{why['breakout']}", []


def track(codes: list[str], by: dict, leaders: dict, bars: dict, data_day: int) -> list[dict]:
    """跟踪名单。昨天的状态用去掉最后一根日线重算，不依赖上一份报告；高点 = 最近 42 根（平台最长窗口）的最高价；
    低点：有平台的用平台低点，没有的用高点之后的最低价。"""
    out = []
    for code in codes:
        b, row = bars.get(code) or [], by.get(code) or {}
        x = {"code": code, "name": row.get("name", ""), "row": row, "bars": b, "leader": leaders.get(code, {}), "hits": [], "notes": []}
        out.append(x)
        if len(b) < 2 or b[-1].date != data_day:
            x["state"], x["bars"], x["metrics"] = "没有当天日线，没检测", [], None
            continue
        x["state"], x["hits"] = state_of(b, row)
        prev = state_of(b[:-1], row)[0]
        x["prev"] = prev if prev != x["state"] else None
        win = b[-(qs.P.bo_base_max + 1):]
        top = max(range(len(win)), key=lambda i: win[i].h)
        c, closes = b[-1].c, [y.c for y in b]
        v20 = sum(y.v for y in b[-21:-1]) / len(b[-21:-1])
        base_low = next((h.metrics.get("base_low") for h in x["hits"] if h.setup == "breakout"), None)
        x["metrics"] = {"close": c, "chg1": c / b[-2].c - 1, "high": win[top].h, "high_date": win[top].date,
                        "days": len(win) - 1 - top, "low": base_low or min((y.l for y in win[top + 1:]), default=None),
                        "dist": win[top].h / c - 1, "adr": qs.adr(b), "rvol": b[-1].v / v20 if v20 else None,
                        "sma10": qs.sma(closes, 10), "sma20": qs.sma(closes, 20)}
    return out


def track_notes(data: Data, watch: list[dict], picks: list[dict]) -> None:
    """跟踪名单里符合形态的，补上并购 / 财报 / 催化剂备注；已经在主名单里查过的直接用。"""
    done = {(x["code"], x["hit"].setup): x for x in picks}
    items = [(w, done.get((w["code"], h.setup)) or {"code": w["code"], "name": w["name"], "row": w["row"], "hit": h,
                                                     "bars": w["bars"], "leader": w["leader"]}) for w in watch for h in w["hits"]]
    enrich(data, [x for _, x in items if "industry" not in x])
    for w, x in items:
        if x.get("deal") and x["deal"][0] == "target":
            w["state"] = "正在被收购，不看形态"
            w["notes"] = [x["deal"][1]]
            continue
        w["notes"] += [n for n in x["hit"].notes if n not in w["notes"]]


def scan(data: Data, setups=SETUPS, top_pct: float = TOP_PCT, watch: list[str] = ()) -> dict:
    index = {s: data.bars(f"US.{s}") for s in ("SPY", "QQQ")}
    regime = {s: qs.market_regime(b) for s, b in index.items()}
    data_day = index["SPY"][-1].date
    univ = data.universe()
    by = {r["code"]: r for r in univ}
    leaders = rank_leaders(univ, top_pct)
    want = pick(univ, setups, top_pct)
    log.info("全市场 %d 只，初筛 %d 只，开始拉日线", len(univ), len(want))
    seg = pullback(index["QQQ"])
    with ThreadPoolExecutor(1) as ex:                            # 行业和日线是两个接口、各自限速，同时取不多花时间
        ind = ex.submit(data.industries, sorted(set(leaders) | set(watch)))
        bars = data.bars_many(sorted(set(want) | set(watch)))
        leader_ind = {c: n for c, n in ind.result().items() if c in leaders}
    picks, reasons, no_data, reject = [], collections.Counter(), [], {}
    for code, which in want.items():
        b = bars.get(code) or []
        if not b or b[-1].date != data_day:                      # 停牌 / 取数失败
            no_data.append(code)
            continue
        hits, why = detect(b, by[code], which)
        for h in hits:
            picks.append({"code": code, "name": by[code]["name"], "row": by[code], "hit": h, "bars": b,
                          "leader": leaders.get(code, {})})
        if "breakout" in why:
            reasons[why["breakout"]] += 1
            reject[code] = why["breakout"]
    enrich(data, picks)
    watched = track(list(watch), by, leaders, bars, data_day)
    track_notes(data, watched, picks)
    excluded = [{"code": x["code"], "name": x["name"], "setup": x["hit"].setup, "why": x["deal"][1]}
                for x in picks if x.get("deal") and x["deal"][0] == "target"]
    gone = {x["code"] for x in excluded}
    picks = [x for x in picks if x["code"] not in gone]
    picks.sort(key=lambda x: (STATUS_ORDER[x["hit"].status], -x["hit"].score))
    for x in picks + watched:
        x["rs"] = change_in(x["bars"], seg)
        x["theme"] = theme(x.get("industry") or leader_ind.get(x["code"], ""))
    status = {x["code"]: x["hit"].status for x in picks if x["hit"].setup == "breakout"}
    lead = [{"code": c, "name": by[c]["name"], "bars": bars[c], "rank": min(leaders[c].values()), "theme": theme(leader_ind.get(c, "")),
             "why": reject.get(c) or ("昨天已突破" if status.get(c) == "triggered" else "")}
            for c in leaders if c not in gone and bars.get(c) and bars[c][-1].date == data_day]
    setups_of = collections.defaultdict(list)
    for x in picks:
        setups_of[x["code"]].append(x["hit"].setup)
    for x in picks:
        x["also"] = [s for s in setups_of[x["code"]] if s != x["hit"].setup]
    return {"data_day": data_day, "live": data.live, "run_at": data.now.strftime("%Y-%m-%d %H:%M ET"), "regime": regime,
            "n_universe": len(univ), "n_leaders": len(leaders), "n_candidates": len(want), "no_data": no_data, "excluded": excluded,
            "breakout_rejects": reasons.most_common(), "pullback": seg, "crowd": crowding(picks, leader_ind), "perf": None, "picks": picks, "watch": watched, "leaders": lead, "setups": list(setups),
            "params": {"min_price": MIN_PRICE, "min_dollar_vol": MIN_DOLLAR_VOL, "top_pct": top_pct}}


def enrich(data: Data, picks: list[dict]) -> None:
    """财报日 / 行业 / EP 新闻。只查入选的；任何一项失败都只是留空。"""
    ind = data.industries(sorted({x["code"] for x in picks}))
    names = data.names(sorted({x["code"] for x in picks if x["hit"].setup == "ep"}))

    def one(x):
        code, h = x["code"], x["hit"]
        x["industry"] = ind[code]
        try:
            x["earnings"] = data.earnings_days(code)
        except (MoomooError, OSError, ValueError, KeyError) as e:
            log.info("%s 财报日取不到：%s", code, e)
            x["earnings"] = []
        iso = lambda d: f"{d // 10000}-{d // 100 % 100:02d}-{d % 100:02d}"   # noqa: E731
        x["next_earnings"] = guess_next_earnings(x["earnings"], iso(h.date))
        if h.setup in ("breakout", "ep"):
            try:
                x["deal"] = takeover(code, x["name"], data.deal_titles(code, x["name"], h.date))
            except (MoomooError, OSError, ValueError, KeyError) as e:
                log.info("%s 并购新闻取不到：%s", code, e)
                h.notes.append("并购新闻没查到（接口出错），自己核实是不是被收购")
            if x.get("deal") and x["deal"][0] == "mention":
                h.notes.append(f"新闻提到并购，先核实：{x['deal'][1][:70].replace('|', '/')}")
        if h.setup == "ep":
            ep = iso(h.metrics["ep_date"])
            x["catalyst"] = "财报" if ep in x["earnings"] else ""
            grow = [g for g in (h.metrics["eps_growth"], h.metrics["rev_growth"]) if g is not None]
            if x["catalyst"] and (not grow or min(grow) < 0.4):
                h.notes.append("原文要求财报 EP 有中高双位数以上的盈利和营收增长，这只不够或没数据")
            try:
                x["news"] = data.headline(code, h.metrics["ep_date"], (*names[code], x["name"]))
            except (MoomooError, OSError, ValueError, KeyError) as e:
                log.info("%s 新闻取不到：%s", code, e)
                x["news"], x["news_error"] = None, True
                h.notes.append("新闻接口出错，催化剂没查到，自己搜")
        elif h.setup == "breakout":
            days = (dt.date.fromisoformat(x["next_earnings"]) - dt.date.fromisoformat(iso(h.date))).days if x["next_earnings"] else None
            if days is None:
                h.notes.append("下次财报日查不到，买之前自己查")
            elif days <= 7:                                      # 推算有误差，3 天放宽到一周提示
                h.notes.append(f"约 {x['next_earnings']} 财报（推算，自己核对）：他建议财报前 3 天内不要买")
            elif days <= 14:
                h.notes.append(f"约 {x['next_earnings']} 财报（按去年同期推算，自己核对），没有利润垫别拿过去")
        if h.setup == "breakout":
            b = x["bars"]
            x["chg1"], a = b[-1].c / b[-2].c - 1, h.metrics["adr"]
            if x["chg1"] > a:
                h.notes.append(f"当天已涨 {pct(x['chg1'], 1)}，超过 ADR {pct(a, 1)}，他一般不追")
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(one, picks))
    by = collections.defaultdict(list)
    for x in picks:
        if x["hit"].setup == "ep":
            by[x["hit"].metrics["ep_date"]].append(x)
    for day, rows in by.items():
        fill_sector_news(data, rows, day)
        for x in rows:
            x["hit"].notes += sector_note(x, rows)
            if unexplained(x) and not x.get("news_error"):
                x["hit"].notes.append(f"{'只有行情播报' if x['news'] else '没查到财报或新闻'}，不知道为什么跳空，按原文不算 EP，先别碰")


def guess_next_earnings(days: list[str], today: str) -> str | None:
    """接口没有未来财报日（期权财报筛选器有，但要实时行情权限）：用去年同期 + 52 周推算，只当提醒用。
    推出来超过 100 天的不算数：美股按季报，说明中间缺了记录（刚上市或只有半年报），宁可写查不到。"""
    guess = [str(dt.date.fromisoformat(d) + dt.timedelta(days=364)) for d in days[-5:]]
    g = next((g for g in guess if g > today), None)
    return g if g and (dt.date.fromisoformat(g) - dt.date.fromisoformat(today)).days <= 100 else None


def premarket_when(now: dt.datetime) -> str:
    """盘前榜在盘前时段以外返回的是最近一次盘前的旧数据，要写明，不能当成现在的跳空。"""
    d = now.date()
    if is_trading_day(d) and et_datetime(d, "04:00") <= now < et_datetime(d, "09:30"):
        return f"{now:%m-%d %H:%M} ET"
    old = d if is_trading_day(d) and now >= et_datetime(d, "09:30") else prev_trading_day(d)
    return f"现在不是盘前时段，下面是 {old:%m-%d} 盘前的旧数据，只能复盘用"


def premarket(data: Data) -> list[dict]:
    """盘前 EP 候选：跳空 ≥10%，按"有消息 → 盘前量 / 日均量"排。worth = 查得到消息且不是被收购；催化剂好坏要人看。"""
    out, flag = [], ""
    for _ in range(5):
        data.pace["us-pre-market"].wait()
        r = data.c.get("/api/v1.0/quote/rank/us-pre-market", {"page_size": 200, "page_flag": flag})
        items = (r.get("data") or {}).get("items") or []
        out += items
        pg = r.get("pagination") or {}
        flag = pg.get("page_flag") or ""
        if pg.get("completed") or not flag or not items or float(items[-1]["pre_market_change_ratio"]) < qs.P.ep_min_gap * 100:
            break
    by = {r["code"]: r for r in data.universe()}
    rows = {}
    for x in out:
        gap, u = float(x["pre_market_change_ratio"]) / 100, by.get(x["code"])
        if gap < qs.P.ep_min_gap or not u:                      # 不在流动性股票池里的不要
            continue
        vol = float(x["pre_market_volume"])
        adv = (u["volume20"] or 0) / 20
        rows[x["code"]] = {"code": x["code"], "name": u["name"], "gap": gap, "price": float(x["pre_market_price"]),
                           "pm_vol_ratio": vol / adv if adv else 0.0, "pm_turnover": float(x["pre_market_turnover"]),
                           "prior_3m": u["chg63"], "eps_growth": u["eps_growth"], "rev_growth": u["rev_growth"]}
    bars = data.bars_many(sorted(rows))
    ind, names = data.industries(sorted(rows)), data.names(sorted(rows))
    day = int(f"{data.now.date():%Y%m%d}")
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda r: premarket_check(data, r, bars.get(r["code"]) or [], ind[r["code"]], day, names[r["code"]]), rows.values()))
    premarket_judge(data, list(rows.values()), day)
    return sorted(rows.values(), key=lambda r: (not r["worth"], -r["pm_vol_ratio"]))


def premarket_check(data: Data, r: dict, bars: list[Bar], industry: str, day: int, names=()) -> None:
    """补上 ADR、板块，查这只自己的催化剂和并购。"""
    r.update(notes=[], worth=True, catalyst="", news=None, deal=None, news_error=False, industry=industry, theme=theme(industry),
             adr=qs.adr(bars) if len(bars) > qs.P.adr_len else None, ref_day=bars[-1].date if bars else None, ref_close=bars[-1].c if bars else None)
    try:
        if str(dt.date(day // 10000, day // 100 % 100, day % 100)) in data.earnings_days(r["code"]):
            r["catalyst"] = "财报"
    except (MoomooError, OSError, ValueError, KeyError) as e:
        log.info("%s 财报日取不到：%s", r["code"], e)
    try:
        r["news"] = data.headline(r["code"], day, (*names, r["name"]))
        r["deal"] = takeover(r["code"], r["name"], data.deal_titles(r["code"], r["name"], day))
    except (MoomooError, OSError, ValueError, KeyError) as e:
        log.info("%s 新闻取不到：%s", r["code"], e)
        r["news_error"] = True


def premarket_judge(data: Data, rows: list[dict], day: int) -> None:
    """说不清为什么跳空的、正在被收购的不列入"值得看"。要等全部查完，才看得出是不是整个行业一起跳空。"""
    fill_sector_news(data, rows, day)
    for r in rows:
        if r["news_error"]:
            r["worth"] = False
            r["notes"].append("新闻接口出错，催化剂和并购都没查到，自己搜")
            continue
        if r["deal"] and r["deal"][0] == "target":
            r["worth"] = False
            r["notes"].append(f"正在被收购，不是 EP：{r['deal'][1][:70]}")
        elif r["deal"]:
            r["notes"].append(f"新闻提到并购，先核实：{r['deal'][1][:70]}")
        if unexplained(r):
            r["worth"] = False
            r["notes"].append(f"只有行情播报，没说为什么跳空（{r['news']['title'][:60]}）" if r["news"] else "没查到财报或新闻，不知道为什么跳空")
        r["notes"] += sector_note(r, rows)
        if r["ref_day"] is None:
            r["worth"] = False
            r["notes"].append("日线没拿到，算不出 ADR")
        if r["prior_3m"] is not None and r["prior_3m"] > qs.P.ep_quiet_rally:
            r["notes"].append("之前 3 个月已经涨过一段，惊喜程度打折")


def premarket_history(rows: list[dict], day: int) -> list[dict]:
    """盘前名单 → 留底。没有候选也记一行空的，免得分不清"没有"和"没跑"。"""
    keep = ("code", "gap", "price", "pm_vol_ratio", "prior_3m", "eps_growth", "rev_growth", "catalyst", "theme", "adr", "ref_day", "ref_close", "worth")
    out = [{"day": day, "src": "premarket", **{k: r[k] for k in keep}, "level": None, "news": (r["news"] or {}).get("title", ""),
            "sector": (r["news"] or {}).get("sector", "")} for r in rows]
    return out or [{"day": day, "src": "premarket", "code": "", "worth": False}]


def premarket_md(rows: list[dict], when: str) -> str:
    cell = lambda t: str(t).replace("|", "/")   # noqa: E731
    good, bad = [r for r in rows if r["worth"]], [r for r in rows if not r["worth"]]
    L = [f"# 盘前 EP 候选（{when}）", "", f"流动性股票池里盘前跳空 ≥10% 的 {len(rows)} 只，查得到消息的 {len(good)} 只。", ""]
    if good:
        L += ["| 代码 | 盘前涨幅 | 盘前价 | 盘前量 / 日均量 | ADR | 前 3 个月 | 上季净利 / 营收增速 | 板块 | 消息 | 备注 |", "|---|---|---|---|---|---|---|---|---|---|"]
        for r in good:
            news = "；".join(t for t in (r["catalyst"], (r["news"] or {}).get("title", "")) if t)
            L.append(f"| {r['code'][3:]} | {pct(r['gap'], 1, True)} | {price(r['price'])} | {pct(r['pm_vol_ratio'])} | {pct(r['adr'], 1)} | {pct(r['prior_3m'], 0, True)} | "
                     f"{pct(r['eps_growth'])} / {pct(r['rev_growth'])} | {r['theme']} | {cell(news)[:90]} | {cell('；'.join(r['notes']))} |")
        L.append("")
    if bad:
        L += ["## 先别碰", ""] + [f"- {r['code'][3:]} {r['name']} {pct(r['gap'], 1, True)}：{'；'.join(r['notes'])}" for r in bad] + [""]
    L += ["原文的做法：等开盘后量出来（好的 15–30 分钟就成交完日均量），升破开盘区间高点才进，止损当日低点。"
          "上季增速来自筛选器，可能还没包含刚公布的这一季。", ""]
    return "\n".join(L)


# ------------------------------------------------------------------------------------------- 输出
def pct(x, d: int = 0, sign: bool = False) -> str:
    return "—" if x is None else f"{x * 100:{'+' if sign else ''}.{d}f}%"


def price(x: float) -> str:
    return f"{x:,.2f}" if abs(x) < 1000 else f"{x:,.0f}"


def rank_text(x: dict) -> str:
    """三个窗口里最好的涨幅排名（百分位，越小越强）。"""
    return f"前 {max(min(x['leader'].values()), 0.1):.1f}%" if x["leader"] else "—"


def regime_text(regime: dict) -> tuple[str, str]:
    """(ok / mixed / bad, 说明)。SPY、QQQ 都满足才算支持做多。"""
    oks = [r["ok"] for r in regime.values()]
    part = [f"{s} 10 日线{'高于' if r['above'] else '低于'} 20 日线{'、都在上行' if r['rising'] else '、没有都上行'}" for s, r in regime.items()]
    return "ok" if all(oks) else "mixed" if any(oks) else "bad", "；".join(part)


def nasdaq_text(regime: dict) -> str:
    """他本人的口径：直播里说只看纳斯达克，"couldn't care less about S&P 500"。这里用 QQQ 代替。只写出来，不放宽。"""
    return f"只看纳指（他本人的口径，用 QQQ 代替）：{'支持做多' if regime['QQQ']['ok'] else '不支持做多'}"


def context_lines(res: dict) -> list[str]:
    """相对强弱的参照段、板块扎堆。"""
    md = lambda d: f"{d // 100 % 100:02d}-{d % 100:02d}"   # noqa: E731
    seg, c, out = res["pullback"], res["crowd"], []
    out.append(f"相对强弱：近两个月 QQQ 最大一次回撤是 {md(seg['from'])} 到 {md(seg['to'])}，跌 {pct(-seg['chg'], 1)}。"
               "每只写的“QQQ 回撤时”是同一段的涨跌，跌得少或还在涨的更强" if seg else
               f"相对强弱：近两个月 QQQ 没有跌过 {pct(PULLBACK_MIN)}，没有可比的回撤")
    if c["crowded"]:
        out.append("板块扎堆：突破类 {} 只里，{}。同时买几只等于重仓一个板块".format(
            c["n"], "；".join(f"{t} {len(v)} 只（{'、'.join(v)}）" for t, v in c["crowded"])))
    if c["leaders"]:
        out.append(f"1 / 3 / 6 个月涨幅进前 {res['params']['top_pct'] * 100:g}% 的 {c['n_leaders']} 只里最多的板块：" + "、".join(f"{t} {n}" for t, n in c["leaders"]))
    return out


REGIME_CN = {"ok": "支持做多", "mixed": "信号不一致，突破 / EP 先只观察", "bad": "不支持做多，突破 / EP 只观察"}


def perf_rows(trades: list[dict], day: int) -> list[dict]:
    """报告里列出来的单子：今天有结果的 + 还没了结的，新的在前。"""
    xs = [t for t in trades if t["result"] == "trade" and (t["status"] == "open" or t["exit_day"] == day)]
    return sorted(xs, key=lambda t: (-t["trade_day"], t["code"]))


def perf_today(trades: list[dict], day: int) -> list[str]:
    """上一份名单今天怎么样，一类一行。"""
    out = []
    for kind, what in (("breakout", "上一份名单的临近突破"), ("narrow", "上一份名单的窄区突破位"), ("ep", "今早的盘前 EP")):
        ts = [t for t in trades if t["kind"] == kind and t["trade_day"] == day and t["result"] != "held"]
        if ts:
            by = collections.defaultdict(list)
            for t in ts:
                by["当天就止损" if t["result"] == "trade" and t.get("exit_day") == day else qh.RESULT_CN[t["result"]]].append(t["code"][3:])
            out.append(f"{what} {len(ts)} 只：" + "；".join(f"{k} {len(v)}（{'、'.join(v)}）" for k, v in by.items()))
    return out


def perf_lines(trades: list[dict], day: int) -> list[str]:
    return perf_today(trades, day) + qh.summary_text(trades) or ["还没有结果：名单从下一个交易日开始量。"]


def perf_md(trades: list[dict], day: int) -> list[str]:
    L = ["## 名单后续表现（2026-12-28 的名单起记录）", ""] + [f"- {x}" for x in perf_lines(trades, day)] + [""]
    if xs := perf_rows(trades, day):
        L += ["| 代码 | 形态 | 进场日 | 进场价 | 止损 | 现价 / 离场价 | 涨跌 | R | 状态 |", "|---|---|---|---|---|---|---|---|---|"]
        L += [f"| {t['code'][3:]} | {qh.KIND_CN[t['kind']]} | {t['trade_day']} | {price(t['entry'])} | {price(t['stop'])} | {price(t['last'])} | "
              f"{pct(t['pct'], 1, True)} | {t['r']:+.2f} | {t['why'] or '还拿着'} |" for t in xs]
        L.append("")
    L += ["按原文的打法量：升破突破位（EP 是开盘 5 分钟高点）进，止损当日低点，收盘跌破 10 日线走。没算分批止盈、手续费和滑点。", ""]
    return L


def to_markdown(res: dict) -> str:
    ok, txt = regime_text(res["regime"])
    L = [f"# Qullamaggie 选股 {res['data_day']}", "",
         f"运行：{res['run_at']}{'（盘中，当天这根日线还没走完）' if res['live'] else ''}",
         f"股票池：{res['n_universe']} 只（价格 ≥ ${MIN_PRICE:g}、日均成交额 ≥ ${MIN_DOLLAR_VOL / 1e6:g}M），初筛 {res['n_candidates']} 只",
         f"大盘：{REGIME_CN[ok]}（{txt}）", nasdaq_text(res["regime"]), *context_lines(res), ""]
    if res["no_data"]:
        L[-1:] = [f"**{len(res['no_data'])} 只初筛股票没有当天日线（停牌或取数失败），没有检测：{'、'.join(c[3:] for c in res['no_data'])}**", ""]
    groups = [("breakout", "triggered"), ("breakout", "ready"), ("ep", None), ("parabolic_short", None),
              ("parabolic_long", None), ("breakout", "building")]
    for setup, status in groups:
        xs = [x for x in res["picks"] if x["hit"].setup == setup and (status is None or x["hit"].status == status)]
        if setup.split("_")[0] not in res["setups"]:
            continue
        L += [f"## {NAME_CN[setup]}{' · ' + STATUS_CN[status] if status else ''}（{len(xs)}）", ""]
        if not xs:
            L += ["没有符合条件的。", ""]
            continue
        if status == "triggered":
            L += ["| 代码 | 分 | 排名 | 突破日 | 现价 | 突破位 | 高出 | 止损参考（突破日低点） | 止损宽 / ADR | 平台 | QQQ 回撤时 | 行业 | 下次财报约 | 备注 |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
            for x in xs:
                m = x["hit"].metrics
                L.append(f"| {x['code'][3:]} | {x['hit'].score:.0f} | {rank_text(x)} | {m['trigger_date']} | {price(m['close'])} | {price(m['pivot'])} | {pct(m['close'] / m['pivot'] - 1, 1)} | "
                         f"{price(m['stop'])} | {pct(m['stop_width'], 1)} / {pct(m['adr'], 1)} | {m['base_len']} 天 | {pct(x['rs'], 0, True)} | {x['industry']} | {x['next_earnings'] or '未知'} | {'；'.join(x['hit'].notes)} |")
        elif setup == "breakout":
            L += ["| 代码 | 分 | 排名 | 现价 | 突破位 | 距离 | ADR | 之前涨幅 | 平台 | 深度→收窄 | QQQ 回撤时 | 行业 | 下次财报约 | 备注 |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
            for x in xs:
                m = x["hit"].metrics
                L.append(f"| {x['code'][3:]} | {x['hit'].score:.0f} | {rank_text(x)} | {price(m['close'])} | {price(m['pivot'])} | {pct(m['pivot'] / m['close'] - 1, 1, True)} | "
                         f"{pct(m['adr'], 1)} | {pct(m['move'])} | {m['base_len']} 天 | {pct(m['depth'])}→{pct(m['tight'])} | {pct(x['rs'], 0, True)} | {x['industry']} | {x['next_earnings'] or '未知'} | {'；'.join(x['hit'].notes)} |")
        elif setup == "ep":
            L += ["| 代码 | 分 | 日期 | 跳空 | 量比 | 现价 | 止损参考 | 前 3 个月 | 净利 / 营收增速 | 催化剂 | 备注 |", "|---|---|---|---|---|---|---|---|---|---|---|"]
            for x in xs:
                m = x["hit"].metrics
                cat = x["catalyst"] or (x["news"] or {}).get("title", "未查到")[:40].replace("|", "/")
                L.append(f"| {x['code'][3:]} | {x['hit'].score:.0f} | {m['ep_date']} | {pct(m['gap'])} | {m['rvol']:.1f}x | {price(m['close'])} | {price(m['stop'])} | "
                         f"{pct(m['prior_3m'], 0, True)} | {pct(m['eps_growth'])} / {pct(m['rev_growth'])} | {cat} | {'；'.join(x['hit'].notes)} |")
        elif setup == "parabolic_short":
            L += ["| 代码 | 分 | 状态 | 15 日涨幅 | 连涨 | 现价 | 10 日线（目标） | 备注 |", "|---|---|---|---|---|---|---|---|"]
            for x in xs:
                m = x["hit"].metrics
                L.append(f"| {x['code'][3:]} | {x['hit'].score:.0f} | {STATUS_CN[x['hit'].status]} | {pct(m['gain'])} | {m['streak']} 天 | {price(m['close'])} | "
                         f"{price(m['sma10'])}（{pct(m['target_10'])}） | {'；'.join(x['hit'].notes)} |")
        else:
            L += ["| 代码 | 分 | 从高点跌 | 见顶后 | 现价 | 低点 | 备注 |", "|---|---|---|---|---|---|---|"]
            for x in xs:
                m = x["hit"].metrics
                L.append(f"| {x['code'][3:]} | {x['hit'].score:.0f} | {pct(m['drop'])} | {m['days_since_top']} 天 | {price(m['close'])} | {price(m['low'])} | {'；'.join(x['hit'].notes)} |")
        L.append("")
    if res["watch"]:
        L += [f"## 我的跟踪（{len(res['watch'])}）", "", "| 代码 | 现价 | 当天 | 状态 | 近期高点 | 离高点 | 平台 / 高点后低点 | 离 10 / 20 日线 | 量比 | QQQ 回撤时 | 备注 |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
        for w in res["watch"]:
            m, note = w["metrics"], "；".join(([f"昨天：{w['prev']}"] if w.get("prev") else []) + w["notes"]).replace("|", "/")
            if not m:
                L.append(f"| {w['code'][3:]} | — | — | {w['state']} | — | — | — | — | — | — | {note} |")
                continue
            L.append(f"| {w['code'][3:]} | {price(m['close'])} | {pct(m['chg1'], 1, True)} | {w['state']} | {price(m['high'])}（{m['days']} 天前） | "
                     f"{pct(m['dist'], 1, True)} | {price(m['low']) if m['low'] else '—'} | {pct(m['close'] / m['sma10'] - 1, 1, True)} / "
                     f"{pct(m['close'] / m['sma20'] - 1, 1, True)} | {m['rvol']:.1f} | {pct(w['rs'], 0, True)} | {note} |")
        L.append("")
    if res["perf"] is not None:
        L += perf_md(res["perf"], res["data_day"])
    if res["breakout_rejects"]:
        L += ["## 突破候选被淘汰的原因", ""] + [f"- {w}：{n}" for w, n in res["breakout_rejects"]] + [""]
    if res["excluded"]:
        L += ["## 形态符合但正在被收购，已剔除", ""] + [f"- {x['code'][3:]} {x['name']}：{x['why'].replace('|', '/')}" for x in res["excluded"]] + [""]
    L += ["分数只用于同一形态内排序，不是胜率。这里只有日线，进场要看当天开盘区间高点，止损当日低点且不超过 1×ADR。", ""]
    return "\n".join(L)


def to_json(res: dict, bars_keep: int = 130) -> dict:
    def one(x):
        h = x["hit"]
        return {"code": x["code"][3:], "name": x["name"], "setup": h.setup, "status": h.status, "score": h.score,
                "metrics": h.metrics, "notes": h.notes, "also": x["also"], "industry": x.get("industry", ""),
                "mktcap": x["row"].get("mktcap"), "adv": x["row"].get("adv"), "leader": x["leader"],
                "catalyst": x.get("catalyst", ""), "news": x.get("news"), "next_earnings": x.get("next_earnings"),
                "rs": x["rs"], "theme": x["theme"], "chg1": x.get("chg1"),
                "chg": {d: x["row"].get(f"chg{d}") for d in RANK_DAYS},
                "bars": [[b.date, *(round(v, 4) for v in b[1:5]), int(b.v)] for b in x["bars"][-(bars_keep + 50):]]}
    def tracked(w):
        return {"code": w["code"][3:], "name": w["name"], "setup": "track", "status": "track", "label": w["state"], "metrics": w["metrics"],
                "notes": ([f"昨天：{w['prev']}"] if w.get("prev") else []) + w["notes"], "also": [], "leader": w["leader"], "rs": w["rs"],
                "bars": [[b.date, *(round(v, 4) for v in b[1:5]), int(b.v)] for b in w["bars"][-(bars_keep + 50):]]}
    ok, txt = regime_text(res["regime"])
    return {"watch": [tracked(w) for w in res["watch"]], **{k: res[k] for k in ("data_day", "live", "run_at", "n_universe", "n_leaders", "n_candidates", "no_data", "excluded",
                                   "breakout_rejects", "params", "setups", "pullback", "crowd")},
            "regime": res["regime"], "regime_state": ok, "regime_text": f"大盘{REGIME_CN[ok]}。{txt}。{nasdaq_text(res['regime'])}。",
            "context": context_lines(res),
            "perf": None if res["perf"] is None else {"lines": perf_lines(res["perf"], res["data_day"]), "rows": perf_rows(res["perf"], res["data_day"])}, "picks": [one(x) for x in res["picks"]]}


def explain(data: Data, tickers: list[str]) -> None:
    by = {r["code"]: r for r in data.universe()}
    leaders = rank_leaders(list(by.values()))
    for t in tickers:
        code = "US." + t.strip().upper()
        row = by.get(code)
        print(f"\n{t.upper()}" + (f" {row['name']}" if row else "（不在流动性股票池里）"))
        b = data.bars(code)
        if not b:
            print("  没有日线")
            continue
        rk = leaders.get(code)
        print("  涨幅排名：" + ("、".join(f"{d} 日前 {v:.1f}%" for d, v in rk.items()) if rk else f"1 / 3 / 6 个月都没进前 {TOP_PCT * 100:g}%（突破不会入选）"))
        hits, why = detect(b, row or {}, SETUPS)
        for h in hits:
            print(f"  ✔ {NAME_CN[h.setup]} · {STATUS_CN[h.status]}（{h.score:.0f} 分）{'；'.join(h.notes)}")
        for k, w in why.items():
            print(f"  ✘ {NAME_CN[k]}：{w}")


def main(argv=None) -> int:
    global MIN_DOLLAR_VOL, MIN_PRICE
    ap = argparse.ArgumentParser(description="Qullamaggie 三种形态选股")
    ap.add_argument("--setup", default=",".join(SETUPS), help="breakout,ep,parabolic 任选")
    ap.add_argument("--tickers", help="只查这些股票，说明符合 / 不符合的原因")
    ap.add_argument("--premarket", action="store_true", help="盘前 EP 候选")
    ap.add_argument("--top-pct", type=float, default=TOP_PCT * 100, help="涨幅排名取前百分之几（原文 1–2，现用 6）")
    ap.add_argument("--min-dollar-vol", type=float, default=MIN_DOLLAR_VOL / 1e6, help="日均成交额下限，百万美元")
    ap.add_argument("--min-price", type=float, default=MIN_PRICE)
    ap.add_argument("--intraday", action="store_true", help="允许盘中全市场扫描（会和实盘抢 cur-kline 每分钟 30 次的额度）")
    ap.add_argument("--out", default=os.path.join(ROOT, "reports"))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    MIN_DOLLAR_VOL, MIN_PRICE = a.min_dollar_vol * 1e6, a.min_price
    setups = tuple(s.strip() for s in a.setup.split(",") if s.strip())
    if bad := [s for s in setups if s not in SETUPS]:
        ap.error(f"没有这种形态：{bad}")
    data = Data()
    if a.tickers:
        explain(data, a.tickers.split(","))
        return 0
    if a.premarket:
        rows, when = premarket(data), premarket_when(data.now)
        md = premarket_md(rows, when)
        print(md)
        if when.endswith("ET"):                                  # 盘前时段内跑的才留底，旧数据不能当成今天的
            day = f"{data.now.date():%Y%m%d}"
            os.makedirs(a.out, exist_ok=True)
            with open(os.path.join(a.out, f"qulla_pre_{day}.md"), "w") as f:
                f.write(md)
            qh.record(premarket_history(rows, int(day)), os.path.join(a.out, qh.HISTORY))
            print(f"已写 {a.out}/qulla_pre_{day}.md，并留底到 {qh.HISTORY}")
        return 0
    if data.live and not a.intraday:
        print("现在是盘中：全市场扫描会占满 Moomoo cur-kline 每分钟 30 次的限额，影响实盘 Flow Pulse 取 SPX K 线。\n"
              "收盘 15 分钟后再跑；确定实盘没在跑，可以加 --intraday。")
        return 2
    res = scan(data, setups, a.top_pct / 100, load_watchlist())
    os.makedirs(a.out, exist_ok=True)
    custom = any(getattr(a, k) != ap.get_default(k) for k in ("setup", "top_pct", "min_dollar_vol", "min_price"))
    if not custom and not res["live"]:                           # 只有默认参数的收盘名单才留底，否则统计的不是同一套规则
        hist, ledger = qh.record(qh.close_rows(res), os.path.join(a.out, qh.HISTORY)), os.path.join(a.out, qh.TRADES)
        res["perf"] = qh.evaluate(hist, qh.load(ledger), data.bars, data.intraday, res["data_day"])
        qh.save(ledger, res["perf"])
        try:
            qa.close_volume(data.c, a.out, res["data_day"])
        except (MoomooError, OSError, ValueError, KeyError) as e:   # 只是攒校准数据，失败不影响名单
            log.warning("收盘成交量没记上：%s", e)
        qh.save(os.path.join(a.out, qa.NEXT), qa.next_rows(res, regime_text(res["regime"])[0]))
        qh.save(os.path.join(a.out, qa.LEADERS), qa.leader_rows(res))
    stem = os.path.join(a.out, f"qulla_{res['data_day']}")
    md, js = to_markdown(res), to_json(res)
    with open(stem + ".md", "w") as f:
        f.write(md)
    with open(stem + ".json", "w") as f:
        json.dump({**js, "picks": [{k: v for k, v in p.items() if k != "bars"} for p in js["picks"]],
                   "watch": [{k: v for k, v in w.items() if k != "bars"} for w in js["watch"]]}, f, ensure_ascii=False, indent=1)
    from qulla_report import render
    with open(stem + ".html", "w") as f:
        f.write(render(js))
    print(md)
    print(f"已写 {stem}.md / .json / .html；Moomoo 调用 {data.c.calls} 次")
    return 0


if __name__ == "__main__":
    sys.exit(main())
