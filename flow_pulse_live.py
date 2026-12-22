"""
flow_pulse_live.py —— 新版 Flow Pulse 实盘接入（记录 + 点火 / 反转推 Discord（DISCORD_SIGNAL_WEBHOOK_URL）；不下单；用户 12/21 定）
=========================================================================================
每 30 秒一个时间片（整 :00 / :30），用 flow_pulse.FlowPulse 算一次状态，写入
    live/flow_pulse_<日期>.jsonl          每个时间片一行（状态、领先方向、分数、四道 gate、关键量）
    live/flow_pulse_events_<日期>.jsonl   只有 TREND_IGNITION / REVERSAL_CONFIRMED（5 分钟去重后）
收盘随实盘日志一起提交。

数据来源：
* 期权 Flow：flow_stream 采集线程的回调（单腿、买卖两侧、≥ $50,000，0 配额），只取 SPX / SPXW 当天到期（0DTE，12/22 用户定）；
  同一 aggregate_id 多次推送只留最后一版。
* SPX 1 分钟 K 线：Moomoo OpenAPI（moomoo_client，US..SPX）→ 夜航社 REST → 夜航社推送合成，见 refresh_bars()；都不新鲜就 WARMING。
* GEX 快照：夜航社 Heatmap /v1/derived/heatmap/SPX/snapshot，每 5 分钟一次（约 78 次配额 / 天）。
  口径沿用旧 Flow Pulse：最近到期（有 0DTE 用 0DTE）那一档；net GEX = 这一档全部行权价净 GEX 之和；
  前三大节点 = 现价 ±3% 内 |GEX| 最大的 3 个行权价；行权价间距 = flow_pulse.strike_step()。
  快照时间记为"拿到的时刻"（不早于真实可用时刻，不会偷看未来）。

任何异常只写日志，不影响 B / S / A 交易。
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import os
import threading
import time

import flow_pulse as fp

log = logging.getLogger("yhs.flow_pulse")

SPX_TICKERS = {"SPX", "SPXW"}
KEEP_FLOW_S = 900            # flow 只留最近 15 分钟（窗口最长 10 分钟）
GEX_EVERY_S = 300
STALE_BAR_S = 150          # 最新 1 分钟 K 线结束时刻落后超过 150 秒 = 过期（延时行情）
GEX_BAND_PCT = 0.03
HEATMAP_SPX = "/v1/derived/heatmap/SPX/snapshot"
BARS_SPX = "/v1/stocks/bars/SPX"              # 夜航社 SPX 1 分钟 K 线（bar_at = 开始时刻 UTC；每 20 根 1 次配额，每次返回当天全部）
INDEX_NOW_SPX = "/v1/stocks/index-price-now/SPX"   # 夜航社 SPX 最新点位（每次 1 次配额）
REST_BARS_UNTIL = "12:30"    # 12/21 用户定：12:30 前每分钟拉一次 1 分钟 K 线，之后每 30 秒拉一次 index-price-now
REST_WAIT_S = 3.0            # 备用 K 线请求最多让时间片等几秒
REST_BAR_DELAY_S = 5         # 分钟收完 5 秒后再拉，给服务端成形时间


def _parse_t(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def flow_from_row(r: dict, day: dt.date) -> fp.Flow | None:
    """flow_stream 原始行 → flow_pulse.Flow；不是 SPX 单腿、不是 day 当天到期（0DTE）、缺字段的返回 None。"""
    if str(r.get("ticker") or "").upper() not in SPX_TICKERS:
        return None
    # 12/22 用户定：只算 0DTE（之前全部到期都算；12/21 实测超过 45 天到期的占 SPX 大单权利金约 67%，0DTE 只占约 11%）
    if str(r.get("expiration") or "")[:10] != day.isoformat():
        return None
    # 夜航社单腿 order 的 leg_count 实际是 0（12/18、12/21 实盘全部如此）；1 也按单腿，≥ 2 才是多腿
    if r.get("kind") not in (None, "order") or (r.get("leg_count") not in (None, 0, 1)):
        return None
    t = _parse_t(r.get("occurred_at"))
    k = r.get("min_strike_usd") if r.get("min_strike_usd") is not None else r.get("max_strike_usd")
    prem, n = r.get("premium_usd"), r.get("contracts")
    if t is None or k is None or prem is None or n is None or str(r.get("right") or "")[:1].upper() not in ("C", "P"):
        return None
    return fp.Flow(time=t, right=str(r["right"])[:1].upper(), side=str(r.get("side") or ""), strike=float(k),
                   premium_usd=float(prem), contracts=float(n), has_sweep=bool(r.get("has_sweep")),
                   contract=str(r.get("contract_symbol") or ""))


def gex_from_heatmap(payload: dict, today: dt.date, fetched_at: dt.datetime) -> fp.GexSnap | None:
    d = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(d, dict):
        return None
    try:
        spot = float(d.get("spot_usd"))
    except (TypeError, ValueError):
        return None
    cells = [c for c in d.get("cells") or [] if isinstance(c, dict) and c.get("net_dealer_gex_usd") is not None
             and c.get("strike_usd") is not None and c.get("expiration")]
    exps = sorted({str(c["expiration"]) for c in cells if str(c["expiration"]) >= today.isoformat()})
    if not exps or spot <= 0:
        return None
    exp = exps[0]
    rows = [(float(c["strike_usd"]), float(c["net_dealer_gex_usd"])) for c in cells if str(c["expiration"]) == exp]
    near = [(k, v) for k, v in rows if abs(k - spot) <= spot * GEX_BAND_PCT]
    nodes = tuple(k for k, _ in sorted(near, key=lambda kv: -abs(kv[1]))[:3])
    return fp.GexSnap(time=fetched_at, net_gex=sum(v for _, v in rows), nodes=nodes,
                      strike_step=fp.strike_step([k for k, _ in rows], spot))


def bars_from_rest(payload: dict) -> list:
    """/v1/stocks/bars 响应 → flow_pulse.Bar（bar_at 已是开始时刻）。"""
    d = payload.get("data") if isinstance(payload, dict) else None
    out = {}
    for b in (d or {}).get("bars") or []:
        t = _parse_t(b.get("bar_at"))
        try:
            c, h, lo = float(b["close_usd"]), float(b["high_usd"]), float(b["low_usd"])
        except (KeyError, TypeError, ValueError):
            continue
        if t is not None and c > 0:
            out[t] = fp.Bar(time=t, close=c, high=h, low=lo)
    return [out[k] for k in sorted(out)]


def discord_embed(ev: dict, snap: fp.Snapshot, bar_src: str | None) -> dict:
    """点火 / 反转确认 → Discord embed（参照 dannycyf9 的【V2 点火】格式：标题带方向、现价 · 时间、分数、依据、仅供观察）。"""
    bull = ev["direction"] == fp.CALL
    side = "多头" if bull else "空头"
    kind = "⚡ 点火" if ev["state"] == fp.TREND_IGNITION else "↺ 反转确认"
    f = snap.features
    t = dt.datetime.fromisoformat(ev["time"]).astimezone(fp.ET)
    g = ev["gates"]
    lead, opp = (fp.CALL, fp.PUT) if bull else (fp.PUT, fp.CALL)
    gates = " · ".join(f"{k} {g[lead][k]}/{g[opp][k]}" for k in ("G1", "G2", "G3", "G4"))
    why = [f"5 分钟 {ev['spot_move']:+.2f} 点"]
    if f is not None:
        why.append("负 gamma" if f.short_gamma else ("正 gamma" if f.net_gex is not None else "无 GEX"))
        if f.near_node:
            why.append("靠近 GEX 节点")
        why.append(f"同向 sweep {f.sweeps_4m[lead]}")
        why.append(f"60 秒净流 ${f.fast_net_60s / 1000:+,.0f}k")
        why.append(f"量能加速 {f.vol_accel:.2f}×")
    src = {"moomoo": "Moomoo", "yhs_bars": "夜航社 1 分钟 K 线", "yhs_index": "夜航社指数价合成"}.get(bar_src or "", "—")
    return {
        "title": f"【Flow Pulse】{kind} SPX {side}",
        "color": 0x22C55E if bull else 0xEF4444,
        "fields": [
            {"name": "现价 · 时间", "value": f"{ev['spot']:.2f} ｜ {t:%H:%M:%S} ET"},
            {"name": "分数", "value": f"领先 {ev['lead_score']} / 对面 {ev['opp_score']} · 差 {ev['margin']} · "
                                      f"{ev['aligned_gates']} 道 gate 确认", "inline": True},
            {"name": f"四道 gate（{side} / 对面）", "value": gates, "inline": True},
            {"name": "触发依据", "value": " · ".join(why)},
        ],
        "footer": {"text": f"新版 Flow Pulse v1.0 · 只算 0DTE · K 线 {src} · 仅供观察，未下单"},
        "timestamp": t.astimezone(dt.timezone.utc).isoformat(),
    }


def slim(snap: fp.Snapshot) -> dict:
    f = snap.features
    out = {"t": snap.t.isoformat(), "state": snap.state}
    if f is not None:
        out.update(spot=f.spot, spot_move=round(f.spot_move, 2), bounce_up=round(f.bounce_up, 2), bounce_down=round(f.bounce_down, 2),
                   fast_net=round(f.fast_net_60s), ratio_60s=round(f.ratio_60s, 3), vol_accel=round(f.vol_accel, 2),
                   ratio_5m=round(f.ratio_5m, 3), delta_3m=round(f.delta_3m, 3), band_imb=round(f.band_imb_10m, 3),
                   band_n=f.band_count_10m, band_cts=f.band_contracts_10m, sweeps=dict(f.sweeps_4m), net_gex=f.net_gex, short_gamma=f.short_gamma,
                   near_node=f.near_node)
    if snap.lead_side:
        out.update(lead=snap.lead_side, lead_score=snap.lead_score, opp_score=snap.opp_score, margin=snap.margin,
                   gates_ok=snap.aligned_gates,
                   gates={s: [snap.gates[s][k] for k in ("G1", "G2", "G3", "G4")] for s in snap.gates})
    return out


class FlowPulseLive:
    def __init__(self, day: dt.date, out_dir: str = "live", moomoo=None, yhs_client=None,
                 start_hhmm: str = "09:30", until_hhmm: str = "16:00", index_builder=None):
        self.day = day
        self.index_builder = index_builder     # spx_index_bars.IndexBarBuilder（夜航社 SPX 点位合成的 1 分钟 K 线）
        self.bar_source = None
        self.index_feed = None
        self.rest_bars: list = []          # 夜航社 /v1/stocks/bars 拿到的当天 1 分钟 K 线
        self.rest_bar_minute = None        # 上次拉 K 线对应的分钟（每分钟最多一次）
        self.rest_calls = {"bars": 0, "now": 0}
        self.rest_errors = 0
        self.out_dir = out_dir
        self.moomoo = moomoo
        self.yhs = yhs_client
        self.start_hhmm, self.until_hhmm = start_hhmm, until_hhmm
        self.engine = fp.FlowPulse("SPX", params=fp.Params(close_hhmm=until_hhmm))   # 尾盘 = 收盘前 30 分钟
        self.notifier = None               # notify.DiscordNotifier（12/21 用户定：点火 / 反转推单独的 Webhook）
        self.n_pushed = 0
        self.lock = threading.Lock()
        self.flows: dict = {}          # aggregate_id → Flow
        self.bars: list = []
        self.gex: list = []
        self.last_gex_at = None            # time.monotonic() 刻度；None = 还没拉过（开机不久 monotonic 可能 < 300）
        self.n_slices = self.n_events = self.bar_errors = self.gex_errors = self.stale_bars = 0
        self._stop = threading.Event()
        d = day.isoformat()
        self.path = os.path.join(out_dir, f"flow_pulse_{d}.jsonl")
        self.events_path = os.path.join(out_dir, f"flow_pulse_events_{d}.jsonl")
        self.thread = None
        self._jobs: dict = {}          # 后台请求：名字 → 线程

    # ------------------------------------------------------------ 数据进来
    def on_flow_rows(self, rows) -> None:
        got = []
        for r in rows:
            f = flow_from_row(r, self.day)
            if f is not None:
                got.append((str(r.get("aggregate_id") or id(r)), f))
        if got:
            with self.lock:
                for k, f in got:
                    self.flows[k] = f

    def restore(self, raw_path: str, now: dt.datetime) -> tuple[int, int]:
        """盘中重启：从 Flow 采集的原始文件读回最近 15 分钟的 flow，从事件文件读回已推送过的事件。
        不读回的话 5 / 10 分钟窗口从 0 开始积累，会出假点火（12/21 12:29），5 分钟内的同向事件也可能重复推送。"""
        n_flow = n_ev = 0
        if os.path.exists(raw_path):
            lo = now - dt.timedelta(seconds=KEEP_FLOW_S)
            rows = {}
            with open(raw_path, encoding="utf-8") as f:
                for ln in f:
                    try:
                        o = json.loads(ln)
                        r = o["row"]
                    except (ValueError, KeyError, TypeError):
                        continue           # 进程被停时可能留下半行
                    t = _parse_t(r.get("occurred_at"))
                    if t is not None and t >= lo:
                        rows[r.get("aggregate_id") or ln] = r
            before = len(self.flows)
            with self.lock:
                live = dict(self.flows)
            self.on_flow_rows(rows.values())
            with self.lock:
                self.flows.update(live)    # 已经实时收到的版本更新，优先
            n_flow = len(self.flows) - before
        if os.path.exists(self.events_path):
            with open(self.events_path, encoding="utf-8") as f:
                for ln in f:
                    try:
                        e = json.loads(ln)
                        key, at = (e["state"], e["direction"]), dt.datetime.fromisoformat(e["time"]).timestamp()
                        self.engine._emitted[key] = max(at, self.engine._emitted.get(key, 0.0))
                        n_ev += 1
                    except (ValueError, KeyError, TypeError):
                        continue
        return n_flow, n_ev

    def _flows_upto(self, t: dt.datetime):
        lo = t - dt.timedelta(seconds=KEEP_FLOW_S)
        with self.lock:
            for k in [k for k, f in self.flows.items() if f.time < lo]:
                del self.flows[k]
            return [f for f in self.flows.values() if f.time <= t]

    def _bg(self, name: str, fn, *args) -> threading.Thread:
        """夜航社请求放后台线程，同名的上一次没回来就不再发：限频时不能卡住时间片（12/22 因此漏了 68 片）。"""
        th = self._jobs.get(name)
        if th is None or not th.is_alive():
            th = self._jobs[name] = threading.Thread(target=fn, args=args, name=f"fp-{name}", daemon=True)
            th.start()
        return th

    def refresh_rest(self, now: dt.datetime) -> None:
        """夜航社 REST（12/21 用户定）：REST_BARS_UNTIL 前每分钟收完后拉一次当天 1 分钟 K 线；之后每个时间片拉一次
        index-price-now，点位喂进合成器（和推送点位合在一起合成 K 线）。12/22 起只在 Moomoo 不可用时才调用。"""
        if self.yhs is None:
            return
        et = now.astimezone(fp.ET)
        try:
            if et.strftime("%H:%M") < REST_BARS_UNTIL:
                minute = et.replace(second=0, microsecond=0)
                if minute != self.rest_bar_minute and (et.second >= REST_BAR_DELAY_S or not self.rest_bars):
                    self.rest_bar_minute = minute
                    p = self.yhs.get(BARS_SPX, {"interval": "1m", "from": self.day.isoformat(),
                                                "to": self.day.isoformat(), "limit": 1000})
                    self.rest_calls["bars"] += 1
                    # 只留拉取时已收完的：正在走的那根会在下一个时间片被当成已收完的 bar（价格其实是半分钟时的）
                    bars = [b for b in bars_from_rest(p) if b.time + dt.timedelta(minutes=1) <= now]
                    if bars:
                        self.rest_bars = bars
            elif self.index_builder is not None:
                p = self.yhs.get(INDEX_NOW_SPX)
                self.rest_calls["now"] += 1
                d = p.get("data") if isinstance(p, dict) else None
                if isinstance(d, dict):
                    self.index_builder.add(d.get("index_points"), d.get("as_of"))
        except Exception as e:  # noqa: BLE001
            self.rest_errors += 1
            if self.rest_errors <= 5 or self.rest_errors % 50 == 0:
                log.warning("【Flow Pulse】夜航社 SPX REST 失败（第 %d 次）：%s", self.rest_errors, e)

    def _fresh(self, bars, now):
        if not bars:
            return False, None
        lag = (now - (bars[-1].time + dt.timedelta(minutes=1))).total_seconds() if now is not None else 0.0
        return lag <= STALE_BAR_S, lag

    def refresh_bars(self, now: dt.datetime | None = None, fetch_rest: bool = False) -> None:
        """SPX 1 分钟 K 线：先用 Moomoo（最近 12 根）；Moomoo 失败或最新一根落后超过 STALE_BAR_S（账户只有延时行情）
        就改用夜航社 index-price 推送合成的 K 线（spx_index_bars）；两边都不新鲜 → 这个时间片不给 K 线（WARMING）。"""
        mm_lag = None
        if self.moomoo is not None:
            try:
                bars = self.moomoo.spx_bars(12)
                ok, mm_lag = self._fresh(bars, now)
                if ok:
                    self.bars, self.bar_source = bars, "moomoo"
                    return
            except Exception as e:  # noqa: BLE001
                self.bar_errors += 1
                if self.bar_errors <= 5 or self.bar_errors % 50 == 0:
                    log.warning("【Flow Pulse】Moomoo SPX K 线失败（第 %d 次）：%s", self.bar_errors, e)
        if fetch_rest and self.yhs is not None:
            self._bg("rest", self.refresh_rest, now).join(REST_WAIT_S)     # 最多等几秒，没回来就先用推送合成的
        if self.rest_bars and now is not None:
            bars = [b for b in self.rest_bars if b.time + dt.timedelta(minutes=1) <= now][-12:]
            ok, _ = self._fresh(bars, now)
            if ok:
                if self.bar_source != "yhs_bars":
                    log.info("【Flow Pulse】SPX K 线用夜航社 1 分钟 K 线接口（Moomoo 落后 %s 秒）",
                             "—" if mm_lag is None else f"{mm_lag:.0f}")
                self.bars, self.bar_source = bars, "yhs_bars"
                return
        if self.index_builder is not None and now is not None:
            bars = self.index_builder.completed(now)[-12:]
            ok, ix_lag = self._fresh(bars, now)
            if ok:
                if self.bar_source != "yhs_index":
                    log.info("【Flow Pulse】SPX K 线改用夜航社指数价合成（Moomoo 落后 %s 秒）",
                             "—" if mm_lag is None else f"{mm_lag:.0f}")
                self.bars, self.bar_source = bars, "yhs_index"
                return
        if self.moomoo is None and self.index_builder is None:
            return
        self.stale_bars += 1
        if self.stale_bars <= 3 or self.stale_bars % 60 == 0:
            log.warning("【Flow Pulse】SPX K 线不新鲜（Moomoo 落后 %s 秒、夜航社合成无新 bar；第 %d 次），本时间片不计算",
                        "—" if mm_lag is None else f"{mm_lag:.0f}", self.stale_bars)
        self.bars, self.bar_source = [], None

    def refresh_gex(self, now: dt.datetime) -> None:
        if self.yhs is None or (self.last_gex_at is not None and time.monotonic() - self.last_gex_at < GEX_EVERY_S):
            return
        self.last_gex_at = time.monotonic()
        try:
            g = gex_from_heatmap(self.yhs.get(HEATMAP_SPX), self.day, now)
            if g is not None:
                self.gex = (self.gex + [g])[-3:]
        except Exception as e:  # noqa: BLE001
            self.gex_errors += 1
            log.warning("【Flow Pulse】SPX Heatmap 失败（第 %d 次）：%s", self.gex_errors, e)

    # ------------------------------------------------------------ 每个时间片
    def tick(self, t: dt.datetime) -> fp.Snapshot:
        snap = self.engine.step(t, self._flows_upto(t), self.bars, self.gex)
        self.n_slices += 1
        rec = slim(snap)
        rec["bar_src"] = self.bar_source
        _append(self.path, rec)
        for ev in snap.events:
            self.n_events += 1
            _append(self.events_path, ev)
            if self.notifier is not None:
                try:
                    if self.notifier.send(embeds=[discord_embed(ev, snap, self.bar_source)]):
                        self.n_pushed += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("【Flow Pulse】Discord 推送失败：%s", e)
            log.info("【Flow Pulse】%s %s 领先 %d / 对面 %d、%d 道 gate、现价 %.2f（5 分钟 %+.2f 点）",
                     "点火" if ev["state"] == fp.TREND_IGNITION else "反转确认", ev["direction"], ev["lead_score"],
                     ev["opp_score"], ev["aligned_gates"], ev["spot"], ev["spot_move"])
        return snap

    def run(self) -> None:
        from config import et_now
        log.info("【Flow Pulse】新版点火识别启动（不下单；Discord %s）：SPX 0DTE，K 线 %s，GEX 每 5 分钟，%s–%s ET",
                 "开" if self.notifier else "关",
                 " → ".join(x for x in ("Moomoo" if self.moomoo else "",
                                        f"夜航社 REST（{REST_BARS_UNTIL} 前 1 分钟 K 线、之后 index-price-now）" if self.yhs else "",
                                        "夜航社推送合成" if self.index_feed else "") if x),
                 self.start_hhmm, self.until_hhmm)
        while not self._stop.is_set():
            now = et_now()
            hhmm = now.strftime("%H:%M")
            if hhmm >= self.until_hhmm:
                break
            nxt = now.replace(second=0 if now.second < 30 else 30, microsecond=0) + dt.timedelta(seconds=30)
            if self._stop.wait(max(0.0, (nxt - et_now()).total_seconds())):
                break
            if nxt.strftime("%H:%M") < self.start_hhmm or nxt.strftime("%H:%M") >= self.until_hhmm:
                continue
            try:
                self.refresh_bars(nxt, fetch_rest=True)
                self._bg("gex", self.refresh_gex, nxt)
                self.tick(nxt)
            except Exception as e:  # noqa: BLE001
                log.warning("【Flow Pulse】时间片 %s 出错：%s", nxt.strftime("%H:%M:%S"), e)
        log.info("【Flow Pulse】%s：%d 个时间片、%d 个事件（Moomoo K 线失败 %d 次、K 线过期 %d 次、Heatmap 失败 %d 次；"
                 "夜航社 K 线接口 %d 次、index-price-now %d 次、REST 失败 %d 次；Discord 推送 %d 条）→ %s",
                 self.day, self.n_slices, self.n_events, self.bar_errors, self.stale_bars, self.gex_errors,
                 self.rest_calls["bars"], self.rest_calls["now"], self.rest_errors, self.n_pushed, self.path)

    def stop(self) -> None:
        self._stop.set()


def _append(path: str, rec: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def start_background(cfg, day: dt.date, flow_rec, until_hhmm: str = "16:00", out_dir: str = "live"):
    """实盘用。SPX K 线来源按优先级：Moomoo（有密钥且不延时）→ 夜航社 REST（12:30 前 1 分钟 K 线接口，之后
    index-price-now 每 30 秒）→ 夜航社推送 index-price 合成（有本机中转时）；至少要有一个；
    没有 Flow 采集就不启动（只写一行日志）。"""
    if flow_rec is None:
        log.info("【Flow Pulse】Flow 采集没有启动，今天不跑新版点火识别")
        return None
    mm = None
    try:
        from moomoo_client import MoomooClient
        mm = MoomooClient()
    except Exception as e:  # noqa: BLE001
        log.warning("【Flow Pulse】Moomoo 客户端不可用（只用夜航社指数价合成 K 线）：%s", e)
    feed = None
    try:
        import spx_index_bars
        feed = spx_index_bars.start_from_env(until_hhmm=until_hhmm)
    except Exception as e:  # noqa: BLE001
        log.warning("【Flow Pulse】夜航社 SPX 指数价启动失败：%s", e)
    try:
        from yhs_client import YHSClient
        yc = YHSClient(cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("【Flow Pulse】夜航社客户端不可用（GEX、夜航社 SPX REST 缺失）：%s", e)
        yc = None
    if mm is None and feed is None and yc is None:
        log.warning("【Flow Pulse】SPX K 线一个来源都没有（Moomoo、夜航社 REST、夜航社推送），今天不跑")
        return None
    builder = feed.builder if feed else None
    if builder is None and yc is not None:
        import spx_index_bars
        builder = spx_index_bars.IndexBarBuilder()      # 没有推送时，index-price-now 的点位也要有地方合成
    fpl = FlowPulseLive(day, out_dir=out_dir, moomoo=mm, yhs_client=yc, until_hhmm=until_hhmm, index_builder=builder)
    fpl.index_feed = feed
    if getattr(cfg, "flow_pulse_discord", True):
        try:
            from notify import DiscordNotifier
            # 12/21 用户定：推到 DISCORD_SIGNAL_WEBHOOK_URL（Spidey Bot 频道），不推 captain-hook（DISCORD_WEBHOOK_URL）；
            # 没配就不推，不退回 captain-hook
            n = DiscordNotifier(os.environ.get("DISCORD_SIGNAL_WEBHOOK_URL", ""), username="Flow Pulse · SPX")
            fpl.notifier = n if n.enabled else None
            if fpl.notifier is None:
                log.info("【Flow Pulse】没有 DISCORD_SIGNAL_WEBHOOK_URL，今天不推 Discord（照常记录）")
        except Exception as e:  # noqa: BLE001
            log.warning("【Flow Pulse】Discord 不可用：%s", e)
    flow_rec.listeners.append(fpl.on_flow_rows)
    try:
        nf, ne = fpl.restore(flow_rec.raw_path, dt.datetime.now(dt.timezone.utc))
        if nf or ne:
            log.info("【Flow Pulse】重启接续：读回最近 15 分钟 %d 笔 SPX flow、今天已推送的 %d 个事件", nf, ne)
    except Exception as e:  # noqa: BLE001
        log.warning("【Flow Pulse】重启接续失败（窗口要重新积累约 10 分钟）：%s", e)

    def _go():
        try:
            fpl.run()
        except Exception as e:  # noqa: BLE001
            log.warning("【Flow Pulse】线程异常退出：%s", e)
    fpl.thread = threading.Thread(target=_go, name="flow-pulse", daemon=True)
    fpl.thread.start()
    return fpl


def finish_background(fpl, timeout_s: float = 40) -> None:
    if fpl is None:
        return
    fpl.stop()
    if getattr(fpl, "index_feed", None) is not None:
        fpl.index_feed.stop()
    if fpl.thread is not None:
        fpl.thread.join(timeout=timeout_s)
    for p in (fpl.path,):          # 时间片记录压缩（~780 行）；事件文件很小，保持原样
        if os.path.exists(p):
            with open(p, "rb") as f, gzip.open(p + ".gz", "wb") as g:
                g.write(f.read())
            os.remove(p)
