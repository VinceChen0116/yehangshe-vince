"""
spx_index_bars.py —— 用夜航社 /v1/stream 的 index-price 推送（SPX 指数点位）自己合成 1 分钟 K 线（0 配额）
=====================================================================================================
用户 12/21 定：Moomoo 账户 us_index 行情权限为 NONE，盘中 SPX 1 分钟 K 线可能是延时的；
新版 Flow Pulse 需要实时 SPX 1 分钟 K 线时，用夜航社推送的 SPX 点位合成（flow_pulse_live 自动切换）。

* 连接：本机中转 stream_hub（环境变量 YHS_STREAM_HUB_URL，run_shared.sh 会设），客户端名 yhs-spx；
  不直连上游（同账户 /v1/stream 只能 1 条连接，直连会和中转抢线 4409）。
* 订阅：{"type":"subscribe","channel":"index-price","tickers":["SPX"]}；数据行 {ticker, index_points, as_of}。
* 合成：按 as_of 所在的美东整分钟分桶；open = 这一分钟第一个点、close = 最后一个点、high / low = 最高 / 最低。
  一根 bar 只有在"下一分钟已经有点位"或"本机时钟过了这一分钟 + GRACE_S"之后才算收完，才交出去
  （flow_pulse 只用已收完的 bar）。一分钟里一个点都没有的，不造 bar（不插值）。
* 心跳：hub 每 25 秒 ping → 回 pong。断线指数退避重连。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import threading
import time

log = logging.getLogger("yhs.spx_index")

GRACE_S = 3.0          # 分钟结束后再等几秒，迟到的点位还能进这根 bar
KEEP_BARS = 30


def _parse_t(s):
    if isinstance(s, (int, float)):
        v = float(s) / (1000.0 if float(s) > 1e12 else 1.0)
        return dt.datetime.fromtimestamp(v, dt.timezone.utc)
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


class IndexBarBuilder:
    """纯逻辑：喂点位，按分钟合成 OHLC。线程安全。"""

    def __init__(self, keep: int = KEEP_BARS):
        self.keep = keep
        self._bars: dict[dt.datetime, list] = {}   # 分钟开始（UTC）→ [open, high, low, close, n, last_ts]
        self._lock = threading.Lock()
        self.last_point_at: dt.datetime | None = None
        self.points = 0

    def add(self, points: float, as_of) -> bool:
        t = _parse_t(as_of)
        try:
            p = float(points)
        except (TypeError, ValueError):
            return False
        if t is None or not p > 0:
            return False
        m = t.astimezone(dt.timezone.utc).replace(second=0, microsecond=0)
        with self._lock:
            b = self._bars.get(m)
            if b is None:
                self._bars[m] = [p, p, p, p, 1, t]
            else:
                if t >= b[5]:
                    b[3], b[5] = p, t          # close = 时间上最后一个点
                b[1], b[2], b[4] = max(b[1], p), min(b[2], p), b[4] + 1
            for k in sorted(self._bars)[:-self.keep]:
                del self._bars[k]
            self.points += 1
            if self.last_point_at is None or t > self.last_point_at:
                self.last_point_at = t
        return True

    def completed(self, now: dt.datetime):
        """now 时刻已经收完的 bar → flow_pulse.Bar 列表（time = 分钟开始）。"""
        from flow_pulse import Bar
        now_u = now.astimezone(dt.timezone.utc)
        with self._lock:
            keys = sorted(self._bars)
            out = []
            for i, k in enumerate(keys):
                end = k + dt.timedelta(minutes=1)
                later_point = i + 1 < len(keys)
                if end > now_u:
                    continue
                if not later_point and (now_u - end).total_seconds() < GRACE_S:
                    continue
                o, h, l, c, _, _ = self._bars[k]
                out.append(Bar(time=k, close=c, high=h, low=l))
            return out

    def on_message(self, msg: dict, ticker: str = "SPX") -> int:
        if msg.get("type") != "data" or msg.get("channel") != "index-price":
            return 0
        n = 0
        for r in msg.get("rows") or []:
            if str(r.get("ticker") or "").upper() == ticker and self.add(r.get("index_points"), r.get("as_of")):
                n += 1
        return n


class IndexPriceFeed:
    """后台线程：连本机中转、订阅 SPX index-price、喂给 IndexBarBuilder。"""

    def __init__(self, hub_url: str, until_hhmm: str = "16:00", ticker: str = "SPX"):
        self.url = hub_url.rstrip("/") + "/yhs-spx"
        self.until = until_hhmm
        self.ticker = ticker
        self.builder = IndexBarBuilder()
        self.status = "未启动"
        self.reconnects = 0
        self._stop = threading.Event()
        self.thread = None

    def _past_until(self) -> bool:
        from config import et_now
        return et_now().strftime("%H:%M") >= self.until

    async def _session(self, websockets):
        async with websockets.connect(self.url, subprotocols=["dataplus-v1", "hub"], ping_interval=None,
                                      open_timeout=20, max_size=2 ** 22) as ws:
            async for raw in ws:
                msg = json.loads(raw)
                t = msg.get("type")
                if t == "ping":
                    await ws.send('{"type":"pong"}')
                elif t == "hello":
                    await ws.send(json.dumps({"type": "subscribe", "id": "spx", "channel": "index-price",
                                              "tickers": [self.ticker]}))
                elif t == "subscribed" and msg.get("channel") == "index-price":
                    self.status = "已订阅"
                    log.info("【SPX 指数价】已订阅 %s index-price（经本机中转）", self.ticker)
                elif t in ("subscribe_rejected", "error"):
                    log.warning("【SPX 指数价】%s", msg)
                else:
                    self.builder.on_message(msg, self.ticker)
                if self._stop.is_set() or self._past_until():
                    await ws.close(1000)
                    return

    async def _run(self):
        import websockets
        backoff = 1.0
        while not self._stop.is_set() and not self._past_until():
            t0 = time.monotonic()
            try:
                await self._session(websockets)
            except Exception as e:  # noqa: BLE001
                self.status = f"断开：{type(e).__name__}"
                log.warning("【SPX 指数价】连接断开：%s: %s", type(e).__name__, str(e)[:160])
            if self._stop.is_set() or self._past_until():
                break
            self.reconnects += 1
            if time.monotonic() - t0 > 120:
                backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    def start(self):
        def _go():
            try:
                asyncio.run(self._run())
            except Exception as e:  # noqa: BLE001
                log.warning("【SPX 指数价】线程退出：%s", e)
        self.thread = threading.Thread(target=_go, name="spx-index", daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self._stop.set()


def start_from_env(until_hhmm: str = "16:00") -> IndexPriceFeed | None:
    url = (os.environ.get("YHS_STREAM_HUB_URL") or "").strip()
    if not url:
        log.info("【SPX 指数价】没有本机中转（YHS_STREAM_HUB_URL），不合成 SPX K 线")
        return None
    return IndexPriceFeed(url, until_hhmm=until_hhmm).start()
