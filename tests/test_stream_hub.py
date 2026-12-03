"""stream_hub：本机行情中转（12/03 用户定）。用假上游（本机 WebSocket，协议同夜航社 /v1/stream）端到端测试：
两个客户端（本仓库 QuoteStream 中转模式 + 模拟 yehangshe-vince-2 的 SPX 微结构客户端）共用一条上游连接。
python3 -m unittest tests.test_stream_hub -v      （0 配额、不联网）"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import websockets   # noqa: F401
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve
except ImportError:   # pragma: no cover
    websockets = None

import stream_hub   # noqa: E402
from config import SystemConfig   # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeUpstream:
    """假夜航社 /v1/stream：hello、25 秒 ping 省略、option-quotes（每连接 max 个）、index-price。记录同时在线连接数。"""
    def __init__(self, max_contracts=200):
        self.max = max_contracts
        self.conns: list = []
        self.max_concurrent = 0
        self.total_conns = 0
        self.subs: dict = {}          # ws → set(contracts)
        self.ticks: dict = {}         # ws → set(tickers)
        self.received: list = []

    async def handler(self, ws):
        self.conns.append(ws)
        self.total_conns += 1
        self.max_concurrent = max(self.max_concurrent, len(self.conns))
        self.subs[ws], self.ticks[ws] = set(), set()
        await ws.send(json.dumps({"type": "hello", "session_id": f"up{self.total_conns}", "heartbeat_interval_seconds": 25}))
        try:
            async for raw in ws:
                m = json.loads(raw)
                self.received.append(m)
                t, ch = m.get("type"), m.get("channel")
                if t == "subscribe" and ch == "option-quotes":
                    for c in m["contracts"]:
                        if len(self.subs[ws]) >= self.max and c not in self.subs[ws]:
                            await ws.send(json.dumps({"type": "subscribe_rejected", "channel": ch, "contracts": [c],
                                                      "id": m.get("id"), "reason": "limit"}))
                            continue
                        if c.startswith("BAD"):
                            await ws.send(json.dumps({"type": "subscribe_rejected", "channel": ch, "contracts": [c],
                                                      "id": m.get("id"), "reason": "invalid"}))
                            continue
                        self.subs[ws].add(c)
                        await ws.send(json.dumps({"type": "subscribed", "channel": ch, "contracts": [c],
                                                  "mode": "live", "id": m.get("id")}))
                elif t == "unsubscribe" and ch == "option-quotes":
                    self.subs[ws] -= set(m["contracts"])
                    await ws.send(json.dumps({"type": "unsubscribed", "channel": ch, "contracts": m["contracts"], "id": m.get("id")}))
                elif t == "subscribe" and ch == "index-price":
                    self.ticks[ws] |= set(m["tickers"])
                    for x in m["tickers"]:
                        await ws.send(json.dumps({"type": "subscribed", "channel": ch, "tickers": [x], "id": m.get("id")}))
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.conns.remove(ws)

    async def push_quotes(self, rows):
        for ws in list(self.conns):
            mine = [r for r in rows if r["contract_symbol"] in self.subs[ws]]
            if mine:
                await ws.send(json.dumps({"type": "data", "channel": "option-quotes", "mode": "live", "rows": mine}))

    async def push_index(self, px):
        for ws in list(self.conns):
            if "SPX" in self.ticks[ws]:
                await ws.send(json.dumps({"type": "data", "channel": "index-price",
                                          "rows": [{"ticker": "SPX", "as_of": "2026-12-03T15:00:00.000Z", "index_points": px}]}))

    async def expire(self, contracts):
        for ws in list(self.conns):
            mine = [c for c in contracts if c in self.subs[ws]]
            if mine:
                self.subs[ws] -= set(mine)
                await ws.send(json.dumps({"type": "unsubscribed", "channel": "option-quotes", "contracts": mine,
                                          "id": None, "reason": "expired"}))

    async def drop_all(self):
        for ws in list(self.conns):
            await ws.close(1013, "upstream restart")


class MicroLike:
    """模拟 yehangshe-vince-2 MicroStream 的报价连接：hello 后订 SPX 指数 + 一批合约，存下收到的行。"""
    def __init__(self, url, contracts):
        self.url, self.contracts = url, contracts
        self.quotes, self.spot, self.msgs, self.hellos, self.closes = {}, None, [], 0, []

    async def run(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                async with connect(self.url, subprotocols=["dataplus-v1", "hub"], compression="deflate",
                                   ping_interval=None, open_timeout=5) as ws:
                    async for raw in ws:
                        m = json.loads(raw)
                        self.msgs.append(m)
                        t = m.get("type")
                        if t == "ping":
                            await ws.send('{"type":"pong"}')
                        elif t == "hello":
                            self.hellos += 1
                            await ws.send(json.dumps({"type": "subscribe", "id": "spx", "channel": "index-price", "tickers": ["SPX"]}))
                            await ws.send(json.dumps({"type": "subscribe", "id": "q", "channel": "option-quotes",
                                                      "contracts": self.contracts}))
                        elif t == "data" and m.get("channel") == "index-price":
                            self.spot = m["rows"][-1]["index_points"]
                        elif t == "data" and m.get("channel") == "option-quotes":
                            for r in m["rows"]:
                                self.quotes[r["contract_symbol"]] = r
                        if stop.is_set():
                            return
            except websockets.exceptions.ConnectionClosed as e:
                self.closes.append(e.rcvd.code if e.rcvd else None)
            except OSError:
                pass
            await asyncio.sleep(0.2)


def q(c, bid, ask):
    return {"contract_symbol": c, "quoted_at": "2026-12-03T15:00:00.000Z", "bid_usd": bid, "ask_usd": ask,
            "mid_usd": (bid + ask) / 2, "bid_size": 5, "ask_size": 7}


class _HubBase(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.th = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.th.start()
        self.up = FakeUpstream(max_contracts=200)
        self.up_port, self.hub_port = free_port(), free_port()
        self.stop = asyncio.Event()
        self.call(self._start_up())

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.stop.set)
        for t in getattr(self, "bg", []):
            self.loop.call_soon_threadsafe(t.cancel)
        time.sleep(0.3)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.th.join(timeout=5)

    def call(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _start_up(self):
        self.up_server = await serve(self.up.handler, "127.0.0.1", self.up_port, subprotocols=["dataplus-v1"],
                                     compression="deflate", ping_interval=None)

    def start_hub(self, up_max=200):
        self.hub = stream_hub.Hub(upstream_url=f"ws://127.0.0.1:{self.up_port}", until_hhmm="99:99", up_max_contracts=up_max)
        ready = asyncio.Event()

        async def go():
            ready_task = asyncio.ensure_future(self.hub.serve(port=self.hub_port, ready=ready))
            await ready.wait()
            return ready_task
        self.bg = [self.call(go())]

    def start_micro(self, contracts):
        m = MicroLike(f"ws://127.0.0.1:{self.hub_port}/gex-micro", contracts)
        self.bg.append(asyncio.run_coroutine_threadsafe(m.run(self.stop), self.loop))
        return m

    def start_quote_stream(self):
        import quote_stream
        with mock.patch.dict(os.environ, {"YHS_STREAM_HUB_URL": f"ws://127.0.0.1:{self.hub_port}"}):
            cfg = SystemConfig.load(None)
            qs = quote_stream.QuoteStream(cfg, until_hhmm="99:99")
        self.assertEqual(qs.hub, f"ws://127.0.0.1:{self.hub_port}")
        qs.thread = threading.Thread(target=qs.run, daemon=True)
        qs.thread.start()
        self.addCleanup(qs.stop)
        return qs

    def wait(self, cond, timeout=8):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if cond():
                return True
            time.sleep(0.05)
        return False



@unittest.skipIf(websockets is None, "websockets 未安装")
class HubEndToEnd(_HubBase):
    def test_shared_single_upstream_and_routing(self):
        self.start_hub()
        spx = [f"SPXW261203C0{6800 + 5 * i:04d}000" for i in range(4)]
        m = self.start_micro(spx)
        qs = self.start_quote_stream()
        qs.set_contracts(["O:NVDA261205C00150000", "NVDA261205P00150000"])
        self.assertTrue(self.wait(lambda: qs.healthy() and len(qs._subscribed) == 2), qs.status)
        self.assertTrue(self.wait(lambda: len(self.hub.up_mode) == 6))
        self.call(self.up.push_quotes([q("NVDA261205C00150000", 2.0, 2.1), q(spx[0], 10.0, 10.4)]))
        self.call(self.up.push_index(6812.5))
        self.assertTrue(self.wait(lambda: qs.get("O:NVDA261205C00150000") is not None))
        self.assertEqual(qs.get("O:NVDA261205C00150000")["ask"], 2.1)
        self.assertTrue(self.wait(lambda: spx[0] in m.quotes and m.spot == 6812.5))
        self.assertNotIn("NVDA261205C00150000", m.quotes)               # 不串号
        self.assertIsNone(qs.get(spx[0]))
        self.assertEqual(self.up.max_concurrent, 1)                      # 上游始终只有 1 条连接
        self.assertEqual(self.up.total_conns, 1)
        # 一方退订不影响另一方仍在用的合约
        qs.set_contracts(["NVDA261205C00150000"])
        self.assertTrue(self.wait(lambda: "NVDA261205P00150000" not in self.hub.up_contracts))
        self.assertIn(spx[0], self.hub.up_contracts)

    def test_capacity_priority_and_backfill(self):
        self.start_hub(up_max=5)
        spx = [f"SPXW261203P0{6800 + 5 * i:04d}000" for i in range(5)]
        m = self.start_micro(spx)
        self.assertTrue(self.wait(lambda: len(self.hub.up_mode) == 5))
        qs = self.start_quote_stream()
        qs.set_contracts(["AMD261205P00200000", "AMD261205C00200000"])   # 本仓库优先：挤掉对方最后 2 个
        self.assertTrue(self.wait(lambda: len(qs._subscribed) == 2), qs.status)
        self.assertTrue(self.wait(lambda: any(x.get("reason") == "hub_capacity" for x in m.msgs)))
        ev = [x for x in m.msgs if x.get("reason") == "hub_capacity"][0]
        self.assertEqual(ev["contracts"], spx[3:])
        self.assertLessEqual(max(len(s) for s in self.up.subs.values()), 5)
        # 平仓后名额空出：对方被挤掉的合约自动补订并收到 subscribed
        qs.set_contracts([])
        self.assertTrue(self.wait(lambda: set(spx) <= set(self.hub.up_mode)))
        self.assertTrue(self.wait(lambda: any(x.get("type") == "subscribed" and spx[4] in (x.get("contracts") or [])
                                              for x in m.msgs[m.msgs.index(ev):])))

    def test_stops_at_until_while_upstream_connected(self):
        """12/03：收盘后上游没断线，中转也要按 --until 准时退出（不能一直挂着）。"""
        clock = {"t": "15:59"}
        with mock.patch.object(stream_hub, "PING_EVERY_S", 0.2):
            self.hub = stream_hub.Hub(upstream_url=f"ws://127.0.0.1:{self.up_port}", until_hhmm="16:05",
                                      now_fn=lambda: clock["t"])
            ready = asyncio.Event()

            async def go():
                task = asyncio.ensure_future(self.hub.serve(port=self.hub_port, ready=ready))
                await ready.wait()
                return task
            task = self.call(go())
            self.bg = [task]
            deadline = time.time() + 5
            while not self.hub.up_connected and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.hub.up_connected)
            clock["t"] = "16:05"
            deadline = time.time() + 5
            while not task.done() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(task.done(), "过了 until 中转应自行结束")

    def test_upstream_drop_reconnects_everyone(self):
        self.start_hub()
        m = self.start_micro(["SPXW261203C06800000"])
        qs = self.start_quote_stream()
        qs.set_contracts(["TSLA261205C00400000"])
        self.assertTrue(self.wait(lambda: qs.healthy() and qs._subscribed))
        self.call(self.up.drop_all())
        self.assertTrue(self.wait(lambda: self.up.total_conns >= 2 and self.hub.up_connected))
        self.assertTrue(self.wait(lambda: m.hellos >= 2))
        self.assertTrue(self.wait(lambda: qs.healthy() and "TSLA261205C00400000" in qs._subscribed))
        self.assertTrue(self.wait(lambda: {"TSLA261205C00400000", "SPXW261203C06800000"} <= set(self.hub.up_mode)))
        self.assertEqual(self.up.max_concurrent, 1)
        self.assertIn(1012, m.closes)

    def test_expired_and_invalid(self):
        self.start_hub()
        m = self.start_micro(["SPXW261203C06800000", "BADSYMBOL"])
        self.assertTrue(self.wait(lambda: "SPXW261203C06800000" in self.hub.up_mode))
        self.assertTrue(self.wait(lambda: any(x.get("type") == "subscribe_rejected" and x.get("reason") == "invalid"
                                              for x in m.msgs)))
        self.call(self.up.expire(["SPXW261203C06800000"]))
        self.assertTrue(self.wait(lambda: any(x.get("reason") == "expired" for x in m.msgs)))
        self.assertTrue(self.wait(lambda: "SPXW261203C06800000" not in self.hub.up_contracts))
        n = len([x for x in self.up.received if x.get("type") == "subscribe" and "BADSYMBOL" in (x.get("contracts") or [])])
        time.sleep(0.5)
        self.assertEqual(n, len([x for x in self.up.received if x.get("type") == "subscribe"
                                 and "BADSYMBOL" in (x.get("contracts") or [])]))   # invalid 不重订

    def test_hub_down_quote_stream_never_goes_direct(self):
        import quote_stream
        with mock.patch.dict(os.environ, {"YHS_STREAM_HUB_URL": f"ws://127.0.0.1:{free_port()}"}), \
                mock.patch.object(quote_stream, "fetch_token", side_effect=AssertionError("不应直连上游")):
            qs = quote_stream.QuoteStream(SystemConfig.load(None), until_hhmm="99:99")
            qs.thread = threading.Thread(target=qs.run, daemon=True)
            qs.thread.start()
            time.sleep(1.5)
            self.assertFalse(qs.healthy())       # 退回 REST
            self.assertFalse(qs.stopped)         # 一直重试中转
            qs.stop()


if __name__ == "__main__":
    unittest.main()


OTHER_REPO = os.environ.get("YHS_VINCE2_DIR", "/home/user/yehangshe-vince-2")


@unittest.skipIf(websockets is None or not os.path.exists(os.path.join(OTHER_REPO, "gexstrat", "micro_stream.py")),
                 "没有 yehangshe-vince-2 代码")
class HubWithRealMicroStream(_HubBase):
    """yehangshe-vince-2 真实的 MicroStream 报价连接（中转模式）+ 本仓库 QuoteStream 共用一条上游。"""
    def test_real_microstream(self):
        sys.path.insert(0, OTHER_REPO)
        try:
            from gexstrat import micro_stream as ms_mod
        finally:
            sys.path.remove(OTHER_REPO)
        import tempfile
        self.start_hub()
        with mock.patch.dict(os.environ, {"YHS_STREAM_HUB_URL": f"ws://127.0.0.1:{self.hub_port}"}):
            self.assertEqual(ms_mod.quote_capacity(), 160)
            ms = ms_mod.MicroStream(out_dir=tempfile.mkdtemp(), alert=False, html=False, flow_pulse=False, key="x")
            ms._fetch_token = mock.Mock(side_effect=AssertionError("中转模式不应换 token"))
            ms._in_session_window = lambda: True
            task = asyncio.run_coroutine_threadsafe(ms._run("quotes"), self.loop)
            self.bg.append(task)
            self.assertTrue(self.wait(lambda: ms.connected["quotes"]))
            qs = self.start_quote_stream()
            qs.set_contracts(["MU261205C00100000", "MU261205P00100000"])
            self.call(self.up.push_index(6812.4))
            self.assertTrue(self.wait(lambda: ms.spot == 6812.4))
            self.assertTrue(self.wait(lambda: len(ms.contracts) == 160 and len(self.hub.up_mode) == 162), len(self.hub.up_mode))
            self.assertEqual(self.up.max_concurrent, 1)
            self.assertLessEqual(max(len(s) for s in self.up.subs.values()), 200)
            c0 = sorted(ms.contracts)[0]
            self.call(self.up.push_quotes([q(c0, 1.0, 1.2), q("MU261205C00100000", 3.0, 3.2)]))
            self.assertTrue(self.wait(lambda: c0 in ms.quotes))
            self.assertNotIn("MU261205C00100000", ms.quotes)
            self.assertTrue(self.wait(lambda: qs.get("MU261205C00100000") is not None))
            # 现价移动 ≥ 25 点：对方重新居中（退订旧的、订新的），本仓库持仓不受影响
            self.call(self.up.push_index(6850.0))
            self.assertTrue(self.wait(lambda: ms.center == 6850.0 and len(self.hub.up_mode) == 162))
            self.assertIn("MU261205C00100000", self.hub.up_mode)
            # 中转挤占：对方被挤掉的合约，旧报价必须清掉
            self.hub.up_max = 161
            victim = self.hub.desired()[161]
            ms.quotes[victim] = q(victim, 9.9, 10.0)
            self.call(self.hub.recompute())
            self.assertTrue(self.wait(lambda: victim not in ms.quotes))
