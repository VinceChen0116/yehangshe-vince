"""
stream_hub.py —— 夜航社行情推送本机中转（/v1/stream：option-quotes、index-price、stock-trades；0 配额）
=========================================================================================
2026-12-03 用户定：同一账户在 /v1/stream 入口只能有 1 条连接，本仓库实盘（B / S 持仓盯仓）和 yehangshe-vince-2
（SPX 0DTE 微结构）都要用。做法：两个程序放在同一个定时会话 / 同一台机器上，由本进程独占上游连接，
在本机开一个与上游**协议相同**的 WebSocket 服务，两边只把连接地址换成本机，消息格式不变。

* 上游：POST /v1/stream/token → data.url，子协议 "dataplus-v1, <token>"，permessage-deflate；25 秒 JSON ping → pong。
* 本机：ws://127.0.0.1:<port>/<客户端名>，子协议 "dataplus-v1"（第二项随便填）。客户端名决定优先级：
  yhs-live（本仓库实盘盯仓）= 0 最高，其它 = 1。
* 上游每条连接最多 200 个 option-quotes 合约、每个 ticker 频道 20 个标的。本进程按（优先级、客户端连入先后、
  合约请求先后）合并成一份清单，前 200 个订上游；排不进去的给对应客户端回 subscribe_rejected（reason "limit"），
  已确认过又被挤掉的回 unsubscribed（reason "hub_capacity"）。名额空出来后自动补订并补发 subscribed 回执。
* 回执 / 数据按各客户端自己订的内容分发；新客户端订已在订的合约，立即补一条 subscribed 和最近一行报价。
* 上游断线：关闭所有本机客户端（1012），客户端按原有逻辑退避重连、重新订阅；上游恢复前本机只接受连接、不发 hello。
  上游 4409（同账户已有连接）→ 60 秒后重试（本进程是这台机器上唯一应该连上游的）；401/402/403 / 4003 / 4009 → 停止。
* 每个本机客户端：hub 每 25 秒发 {"type":"ping"}；90 秒没有任何消息 → 断开。客户端积压超过 5000 条 → 断开（慢消费者）。

用法：python3 stream_hub.py --port 8765 --until 16:05 --log-file logs/stream_hub_<日期>.log
客户端：环境变量 YHS_STREAM_HUB_URL=ws://127.0.0.1:8765 时，quote_stream.py / gexstrat.micro_stream 改连本机。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import itertools
import json
import logging
import os
import random
import sys
import time

log = logging.getLogger("yhs.stream_hub")

UP_MAX_CONTRACTS = 200
UP_MAX_TICKERS = 20
TICKER_CHANNELS = ("index-price", "stock-trades")
CLIENT_PRIORITY = {"yhs-live": 0}
CLIENT_IDLE_S = 90.0
CLIENT_QUEUE_MAX = 5000
PING_EVERY_S = 25.0
UP_SILENT_S = 75.0        # 上游 75 秒没有任何消息（含 25 秒一次的 ping）= 连接已死，断开重连
STOP_CODES = {4003, 4009}


def _now_et_hhmm() -> str:
    from config import et_now
    return et_now().strftime("%H:%M")


class FatalUpstream(RuntimeError):
    pass


def default_token_fn(cfg) -> dict:
    from flow_stream import FatalStreamError, fetch_token
    try:
        return fetch_token(cfg)
    except FatalStreamError as e:
        raise FatalUpstream(str(e)) from e


class Client:
    _seq = itertools.count()

    def __init__(self, ws, name: str):
        self.ws, self.name = ws, name or "anon"
        self.priority = CLIENT_PRIORITY.get(self.name, 1)
        self.seq = next(Client._seq)
        self.order: list[str] = []                 # 请求过的合约（按请求先后）
        self.acked: set[str] = set()               # 已向它发过 subscribed 的合约
        self.limited: set[str] = set()             # 已向它发过 limit 拒绝的合约
        self.tickers: dict[str, list[str]] = {ch: [] for ch in TICKER_CHANNELS}
        self.tick_acked: dict[str, set[str]] = {ch: set() for ch in TICKER_CHANNELS}
        self.hello_sent = False
        self.last_msg = time.monotonic()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def send(self, msg: dict) -> None:
        if self.closed:
            return
        if self.queue.qsize() >= CLIENT_QUEUE_MAX:
            log.warning("【中转】客户端 %s 积压 %d 条，断开（慢消费者）", self.name, self.queue.qsize())
            self.closed = True
            self.queue.put_nowait(None)
            return
        self.queue.put_nowait(json.dumps(msg, ensure_ascii=False))


class Hub:
    def __init__(self, cfg=None, upstream_url: str | None = None, token_fn=None, until_hhmm: str = "16:05",
                 up_max_contracts: int = UP_MAX_CONTRACTS, now_fn=None):
        self.cfg = cfg
        self.upstream_url = upstream_url            # 测试用：直接连这个地址，不换 token
        self.token_fn = token_fn or default_token_fn
        self.until = until_hhmm
        self.now_fn = now_fn or _now_et_hhmm
        self.up_max = up_max_contracts
        self.clients: list[Client] = []
        self.up_ws = None
        self.up_connected = False
        self.up_contracts: set[str] = set()         # 已向上游订阅（含等回执）
        self.up_mode: dict[str, str] = {}           # 上游已确认：合约 → mode
        self.up_rejected: dict[str, str] = {}       # 上游拒绝（invalid 等）：合约 → reason
        self.up_tickers: dict[str, set[str]] = {ch: set() for ch in TICKER_CHANNELS}
        self.up_tick_acked: dict[str, set[str]] = {ch: set() for ch in TICKER_CHANNELS}
        self.last_row: dict[str, dict] = {}         # 合约 → 最近一行报价
        self.last_tick: dict[tuple, dict] = {}      # (频道, 标的) → 最近一行
        self.allocated: list[str] = []
        self.stats = {"up_rows": 0, "up_reconnects": 0, "clients_total": 0}
        self.status = "未启动"
        self._req = itertools.count(1)

    # ------------------------------------------------------------------ 分配
    def desired(self) -> list[str]:
        seen, out = set(), []
        for cl in sorted(self.clients, key=lambda c: (c.priority, c.seq)):
            for c in cl.order:
                if c not in seen and c not in self.up_rejected:
                    seen.add(c)
                    out.append(c)
        return out

    async def _up_send(self, msg: dict) -> None:
        if self.up_ws is not None and self.up_connected:
            await self.up_ws.send(json.dumps(msg))

    async def recompute(self) -> None:
        """按优先级重排上游订阅，并给各客户端补发回执 / 拒绝 / 挤出通知。"""
        want = self.desired()
        alloc = want[:self.up_max]
        alloc_set = set(alloc)
        self.allocated = alloc
        if self.up_connected:
            drop = sorted(self.up_contracts - alloc_set)
            add = [c for c in alloc if c not in self.up_contracts]
            for i in range(0, len(drop), UP_MAX_CONTRACTS):
                await self._up_send({"type": "unsubscribe", "id": f"hub-u{next(self._req)}", "channel": "option-quotes",
                                     "contracts": drop[i:i + UP_MAX_CONTRACTS]})
            for c in drop:
                self.up_contracts.discard(c)
                self.up_mode.pop(c, None)
                self.last_row.pop(c, None)
            for i in range(0, len(add), UP_MAX_CONTRACTS):
                await self._up_send({"type": "subscribe", "id": f"hub-s{next(self._req)}", "channel": "option-quotes",
                                     "contracts": add[i:i + UP_MAX_CONTRACTS]})
            self.up_contracts |= set(add)
            # ticker 频道
            for ch in TICKER_CHANNELS:
                tw, seen = [], set()
                for cl in sorted(self.clients, key=lambda c: (c.priority, c.seq)):
                    for t in cl.tickers[ch]:
                        if t not in seen:
                            seen.add(t)
                            tw.append(t)
                tw = tw[:UP_MAX_TICKERS]
                tadd = [t for t in tw if t not in self.up_tickers[ch]]
                tdrop = sorted(self.up_tickers[ch] - set(tw))
                if tdrop:
                    await self._up_send({"type": "unsubscribe", "id": f"hub-u{next(self._req)}", "channel": ch, "tickers": tdrop})
                    for t in tdrop:
                        self.up_tickers[ch].discard(t)
                        self.up_tick_acked[ch].discard(t)
                        self.last_tick.pop((ch, t), None)
                if tadd:
                    await self._up_send({"type": "subscribe", "id": f"hub-s{next(self._req)}", "channel": ch, "tickers": tadd})
                    self.up_tickers[ch] |= set(tadd)
        # 客户端侧
        for cl in self.clients:
            if not cl.hello_sent:
                continue
            lost = [c for c in cl.order if c not in alloc_set and c not in self.up_rejected]
            evict = [c for c in lost if c in cl.acked]
            if evict:
                cl.acked -= set(evict)
                cl.send({"type": "unsubscribed", "channel": "option-quotes", "contracts": evict, "id": None,
                         "reason": "hub_capacity"})
            newly_limited = [c for c in lost if c not in cl.limited and c not in evict]
            if newly_limited:
                cl.limited |= set(newly_limited)
                cl.send({"type": "subscribe_rejected", "channel": "option-quotes", "contracts": newly_limited,
                         "id": None, "reason": "limit"})
            if self.up_connected:
                self._catch_up(cl)

    def _catch_up(self, cl: Client) -> None:
        """客户端要的、上游已确认的合约 / 标的：补发 subscribed 和最近一行。"""
        by_mode: dict[str, list[str]] = {}
        alloc = set(self.allocated)
        for c in cl.order:
            if c in self.up_mode and c not in cl.acked and c in alloc:
                by_mode.setdefault(self.up_mode[c], []).append(c)
        for mode, cs in by_mode.items():
            cl.acked |= set(cs)
            cl.limited -= set(cs)
            cl.send({"type": "subscribed", "channel": "option-quotes", "contracts": cs, "mode": mode, "id": None})
            rows = [self.last_row[c] for c in cs if c in self.last_row]
            if rows:
                cl.send({"type": "data", "channel": "option-quotes", "mode": mode, "rows": rows})
        for ch in TICKER_CHANNELS:
            ts = [t for t in cl.tickers[ch] if t in self.up_tick_acked[ch] and t not in cl.tick_acked[ch]]
            if ts:
                cl.tick_acked[ch] |= set(ts)
                cl.send({"type": "subscribed", "channel": ch, "tickers": ts, "id": None})
                rows = [self.last_tick[(ch, t)] for t in ts if (ch, t) in self.last_tick]
                if rows:
                    cl.send({"type": "data", "channel": ch, "rows": rows})

    # ------------------------------------------------------------------ 上游消息
    async def on_upstream(self, msg: dict) -> None:
        t, ch = msg.get("type"), msg.get("channel")
        if t == "ping":
            await self._up_send({"type": "pong"})
        elif t == "hello":
            self.up_connected = True
            self.status = "上游已连接"
            log.info("【中转】上游已连接（session %s）", msg.get("session_id"))
            for cl in self.clients:
                self._hello(cl)
            await self.recompute()
        elif t == "subscribed" and ch == "option-quotes":
            cs = msg.get("contracts") or []
            mode = msg.get("mode") or "live"
            for c in cs:
                if c in self.up_contracts:
                    self.up_mode[c] = mode
            for cl in self.clients:
                mine = [c for c in cs if c in cl.order and c in self.up_mode]
                if mine and cl.hello_sent:
                    cl.acked |= set(mine)          # 模式切换（live ↔ snapshot）也照转
                    cl.limited -= set(mine)
                    cl.send({"type": "subscribed", "channel": ch, "contracts": mine, "mode": mode, "id": None})
        elif t == "subscribed" and ch in TICKER_CHANNELS:
            ts = msg.get("tickers") or []
            self.up_tick_acked[ch] |= {x for x in ts if x in self.up_tickers[ch]}
            for cl in self.clients:
                mine = [x for x in ts if x in cl.tickers[ch]]
                if mine and cl.hello_sent:
                    cl.tick_acked[ch] |= set(mine)
                    cl.send({"type": "subscribed", "channel": ch, "tickers": mine, "id": None})
        elif t == "subscribe_rejected":
            log.warning("【中转】上游拒绝订阅：%s", msg)
            if ch == "option-quotes" and msg.get("contracts"):
                cs = msg["contracts"]
                reason = msg.get("reason") or "?"
                for c in cs:
                    self.up_contracts.discard(c)
                    self.up_mode.pop(c, None)
                    if reason == "invalid":
                        self.up_rejected[c] = reason      # 不再重订
                for cl in self.clients:
                    mine = [c for c in cs if c in cl.order]
                    if mine:
                        cl.acked -= set(mine)
                        cl.send({"type": "subscribe_rejected", "channel": ch, "contracts": mine, "id": None, "reason": reason})
                if reason != "invalid":
                    asyncio.get_running_loop().call_later(30, lambda: asyncio.ensure_future(self.recompute()))
            elif ch in TICKER_CHANNELS and msg.get("tickers"):
                for x in msg["tickers"]:
                    self.up_tickers[ch].discard(x)
                for cl in self.clients:
                    mine = [x for x in msg["tickers"] if x in cl.tickers[ch]]
                    if mine:
                        cl.send({"type": "subscribe_rejected", "channel": ch, "tickers": mine, "id": None,
                                 "reason": msg.get("reason")})
            else:   # 整条拒绝（restricted / limit 无合约字段）：原样转给所有客户端
                for cl in self.clients:
                    if cl.hello_sent:
                        cl.send(msg)
        elif t == "unsubscribed" and ch == "option-quotes":
            cs = msg.get("contracts") or []
            if msg.get("reason") == "expired":
                for c in cs:
                    self.up_contracts.discard(c)
                    self.up_mode.pop(c, None)
                    self.last_row.pop(c, None)
                for cl in self.clients:
                    mine = [c for c in cs if c in cl.order]
                    if mine:
                        cl.order = [c for c in cl.order if c not in mine]
                        cl.acked -= set(mine)
                        cl.send({"type": "unsubscribed", "channel": ch, "contracts": mine, "id": None, "reason": "expired"})
        elif t == "data" and ch == "option-quotes":
            rows = msg.get("rows") or []
            self.stats["up_rows"] += len(rows)
            for r in rows:
                c = r.get("contract_symbol")
                if c:
                    self.last_row[c] = r
            for cl in self.clients:
                mine = [r for r in rows if r.get("contract_symbol") in cl.acked]
                if mine:
                    cl.send({"type": "data", "channel": ch, "mode": msg.get("mode"), "rows": mine})
        elif t == "data" and ch in TICKER_CHANNELS:
            rows = msg.get("rows") or []
            self.stats["up_rows"] += len(rows)
            for r in rows:
                if r.get("ticker"):
                    self.last_tick[(ch, r["ticker"])] = r
            for cl in self.clients:
                mine = [r for r in rows if r.get("ticker") in cl.tick_acked[ch]]
                if mine:
                    cl.send({"type": "data", "channel": ch, "rows": mine})
        elif t == "error":
            log.warning("【中转】上游错误：%s", msg)

    # ------------------------------------------------------------------ 本机客户端
    def _hello(self, cl: Client) -> None:
        if cl.hello_sent:
            return
        cl.hello_sent = True
        cl.send({"type": "hello", "session_id": f"hub-{cl.name}-{cl.seq}",
                 "server_time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
                 "heartbeat_interval_seconds": int(PING_EVERY_S), "hub": True})

    async def on_client(self, cl: Client, msg: dict) -> None:
        cl.last_msg = time.monotonic()
        t, ch, rid = msg.get("type"), msg.get("channel"), msg.get("id")
        if t == "pong":
            return
        if t in ("subscribe", "unsubscribe") and ch == "option-quotes":
            cs = msg.get("contracts")
            if not isinstance(cs, list) or not cs or len(cs) > UP_MAX_CONTRACTS or not all(isinstance(x, str) for x in cs):
                cl.send({"type": "error", "id": rid, "code": "invalid_message"})
                return
            cs = [x.upper() for x in cs]
            if t == "subscribe":
                for c in cs:
                    if c not in cl.order:
                        cl.order.append(c)
                bad = [c for c in cs if c in self.up_rejected]
                if bad:
                    cl.send({"type": "subscribe_rejected", "channel": ch, "contracts": bad, "id": rid,
                             "reason": self.up_rejected[bad[0]]})
            else:
                cl.order = [c for c in cl.order if c not in cs]
                cl.acked -= set(cs)
                cl.limited -= set(cs)
                cl.send({"type": "unsubscribed", "id": rid, "channel": ch, "contracts": cs})
            await self.recompute()
        elif t in ("subscribe", "unsubscribe") and ch in TICKER_CHANNELS:
            ts = msg.get("tickers")
            if not isinstance(ts, list) or not ts or len(ts) > UP_MAX_TICKERS or not all(isinstance(x, str) for x in ts):
                cl.send({"type": "error", "id": rid, "code": "invalid_message"})
                return
            ts = [x.upper() for x in ts]
            if t == "subscribe":
                for x in ts:
                    if x not in cl.tickers[ch]:
                        cl.tickers[ch].append(x)
            else:
                cl.tickers[ch] = [x for x in cl.tickers[ch] if x not in ts]
                cl.tick_acked[ch] -= set(ts)
                cl.send({"type": "unsubscribed", "id": rid, "channel": ch, "tickers": ts})
            await self.recompute()
        else:
            cl.send({"type": "error", "id": rid, "code": "invalid_message"})

    async def remove_client(self, cl: Client) -> None:
        if cl in self.clients:
            self.clients.remove(cl)
            cl.closed = True
            cl.queue.put_nowait(None)
            log.info("【中转】客户端 %s 断开", cl.name)
            await self.recompute()

    async def client_handler(self, ws) -> None:
        path = getattr(getattr(ws, "request", None), "path", "/") or "/"
        cl = Client(ws, path.strip("/").split("?")[0])
        self.clients.append(cl)
        self.stats["clients_total"] += 1
        log.info("【中转】客户端 %s 连入（优先级 %d）", cl.name, cl.priority)
        if self.up_connected:
            self._hello(cl)

        async def writer():
            while True:
                item = await cl.queue.get()
                if item is None:
                    break
                await ws.send(item)
            await ws.close(1008 if not self.up_connected else 1000)

        wtask = asyncio.create_task(writer())
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    cl.send({"type": "error", "id": None, "code": "invalid_message"})
                    continue
                await self.on_client(cl, msg)
        except Exception as e:  # noqa: BLE001
            log.info("【中转】客户端 %s 连接结束：%s", cl.name, type(e).__name__)
        finally:
            await self.remove_client(cl)
            wtask.cancel()

    async def close_clients(self, code: int, reason: str) -> None:
        for cl in list(self.clients):
            try:
                await cl.ws.close(code, reason)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 上游连接
    def _past_until(self) -> bool:
        return self.now_fn() >= self.until

    async def _upstream_session(self, websockets) -> None:
        if self.upstream_url:
            url, token = self.upstream_url, "test"
        else:
            tok = await asyncio.to_thread(self.token_fn, self.cfg)
            url, token = tok.get("url") or "wss://stream.yehangshe.com/v1/stream", tok["token"]
        async with websockets.connect(url, subprotocols=["dataplus-v1", token], compression="deflate",
                                      ping_interval=None, max_size=2 ** 24, open_timeout=30) as ws:
            self.up_ws = ws
            self.up_contracts.clear(); self.up_mode.clear(); self.last_row.clear()
            for ch in TICKER_CHANNELS:
                self.up_tickers[ch].clear(); self.up_tick_acked[ch].clear()
            try:
                while True:      # 上游静默死掉时必须断开：否则本机照常 ping，实盘以为报价健康、拿旧价盯仓
                    raw = await asyncio.wait_for(ws.recv(), UP_SILENT_S)
                    await self.on_upstream(json.loads(raw))
                    if self._past_until():      # 12/03：收盘后上游不断线时也要按时退出
                        break
            finally:
                self.up_ws = None
                self.up_connected = False

    async def run_upstream(self) -> None:
        import websockets
        backoff = 1.0
        while not self._past_until():
            t0 = time.monotonic()
            code = None
            try:
                await self._upstream_session(websockets)
            except FatalUpstream as e:
                self.status = f"停止：{e}"
                log.error("【中转】%s", self.status)
                await self.close_clients(1011, "upstream fatal")
                return
            except websockets.exceptions.ConnectionClosed as e:
                code = e.rcvd.code if e.rcvd else None
                log.warning("【中转】上游连接关闭 code=%s reason=%s", code, e.rcvd.reason if e.rcvd else "")
            except Exception as e:  # noqa: BLE001
                log.warning("【中转】上游连接异常：%s: %s", type(e).__name__, str(e)[:200])
            self.up_connected = False
            self.stats["up_reconnects"] += 1
            self.status = f"上游断开（{code}）"
            await self.close_clients(1012, "upstream reconnecting")   # 客户端重连、重新订阅
            if code in STOP_CODES:
                self.status = f"停止：上游关闭码 {code}"
                log.error("【中转】%s", self.status)
                return
            if self._past_until():
                break
            if code == 4409:
                log.error("【中转】上游 4409：同账户已有另一条 /v1/stream 连接（这台机器以外的程序？），60 秒后重试")
                await asyncio.sleep(60)
                continue
            if time.monotonic() - t0 > 120:
                backoff = 1.0
            await asyncio.sleep(backoff + random.random())
            backoff = min(backoff * 2, 30)

    async def heartbeat(self) -> None:
        last_report = 0.0
        while True:
            await asyncio.sleep(PING_EVERY_S)
            if self._past_until() and self.up_ws is not None:   # 兜底：上游没消息时也按时关掉
                try:
                    await self.up_ws.close(1000, "hub until reached")
                except Exception:  # noqa: BLE001
                    pass
            now = time.monotonic()
            for cl in list(self.clients):
                if not cl.hello_sent:          # 上游未连上前不发 hello，客户端也不会发消息：不算空闲
                    cl.last_msg = now
                    continue
                if now - cl.last_msg > CLIENT_IDLE_S:
                    log.warning("【中转】客户端 %s %.0f 秒无消息，断开", cl.name, now - cl.last_msg)
                    try:
                        await cl.ws.close(1008, "idle")
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                cl.send({"type": "ping"})
            if now - last_report >= 300:
                last_report = now
                log.info("【中转】状态 %s｜客户端 %s｜上游合约 %d（已确认 %d）｜指数 %s｜收到 %d 行｜上游重连 %d 次",
                         self.status, ",".join(f"{c.name}:{len(c.order)}" for c in self.clients) or "无",
                         len(self.up_contracts), len(self.up_mode), sorted(self.up_tickers["index-price"]),
                         self.stats["up_rows"], self.stats["up_reconnects"])

    async def serve(self, host: str = "127.0.0.1", port: int = 8765, ready: asyncio.Event | None = None) -> None:
        from websockets.asyncio.server import serve
        async with serve(self.client_handler, host, port, subprotocols=["dataplus-v1"], compression="deflate",
                         ping_interval=None, max_size=2 ** 24):
            log.info("【中转】本机服务 ws://%s:%d 已启动，运行到美东 %s", host, port, self.until)
            if ready is not None:
                ready.set()
            hb = asyncio.create_task(self.heartbeat())
            try:
                await self.run_upstream()
                while not self._past_until():        # 上游致命停止后：保持本机服务，客户端会退回 REST
                    await asyncio.sleep(30)
            finally:
                hb.cancel()
                await self.close_clients(1000, "hub stopped")
        log.info("【中转】结束：收到 %d 行，上游重连 %d 次，客户端连入 %d 次", self.stats["up_rows"],
                 self.stats["up_reconnects"], self.stats["clients_total"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("YHS_STREAM_HUB_PORT", "8765")))
    ap.add_argument("--until", default="16:05", help="美东几点停止（默认 16:05；提前收盘日用 13:05）")
    ap.add_argument("--log-file")
    a = ap.parse_args(argv)
    handlers = [logging.StreamHandler(sys.stdout)]
    if a.log_file:
        os.makedirs(os.path.dirname(a.log_file) or ".", exist_ok=True)
        handlers.append(logging.FileHandler(a.log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                        datefmt="%H:%M:%S", handlers=handlers)
    from config import SystemConfig
    from flow_stream import _ensure_websockets
    cfg = SystemConfig.load(None)
    if not cfg.api_key:
        log.error("【中转】没有 YHS_API_KEY，退出")
        return 1
    if not _ensure_websockets():
        return 1
    asyncio.run(Hub(cfg, until_hhmm=a.until).serve(port=a.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
