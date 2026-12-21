"""
flow_pulse_live.py —— 新版 Flow Pulse 实盘接入（只记录，不推送、不下单；用户 12/21 定）
=========================================================================================
每 30 秒一个时间片（整 :00 / :30），用 flow_pulse.FlowPulse 算一次状态，写入
    live/flow_pulse_<日期>.jsonl          每个时间片一行（状态、领先方向、分数、四道 gate、关键量）
    live/flow_pulse_events_<日期>.jsonl   只有 TREND_IGNITION / REVERSAL_CONFIRMED（5 分钟去重后）
收盘随实盘日志一起提交。

数据来源：
* 期权 Flow：flow_stream 采集线程的回调（单腿、买卖两侧、≥ $50,000，0 配额），只取 SPX / SPXW；
  同一 aggregate_id 多次推送只留最后一版。
* SPX 1 分钟 K 线：Moomoo OpenAPI（moomoo_client，US..SPX），每个时间片取最近 12 根；失败就沿用上一次。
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


def _parse_t(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def flow_from_row(r: dict) -> fp.Flow | None:
    """flow_stream 原始行 → flow_pulse.Flow；不是 SPX 单腿、缺字段的返回 None。"""
    if str(r.get("ticker") or "").upper() not in SPX_TICKERS:
        return None
    if r.get("kind") not in (None, "order") or (r.get("leg_count") not in (None, 1)):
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


def slim(snap: fp.Snapshot) -> dict:
    f = snap.features
    out = {"t": snap.t.isoformat(), "state": snap.state}
    if f is not None:
        out.update(spot=f.spot, spot_move=round(f.spot_move, 2), bounce=round(f.bounce_pts, 2),
                   fast_net=round(f.fast_net_60s), ratio_60s=round(f.ratio_60s, 3), vol_accel=round(f.vol_accel, 2),
                   ratio_5m=round(f.ratio_5m, 3), delta_3m=round(f.delta_3m, 3), band_imb=round(f.band_imb_10m, 3),
                   band_n=f.band_count_10m, sweeps=dict(f.sweeps_4m), net_gex=f.net_gex, short_gamma=f.short_gamma,
                   near_node=f.near_node)
    if snap.lead_side:
        out.update(lead=snap.lead_side, lead_score=snap.lead_score, opp_score=snap.opp_score, margin=snap.margin,
                   gates_ok=snap.aligned_gates,
                   gates={s: [snap.gates[s][k] for k in ("G1", "G2", "G3", "G4")] for s in snap.gates})
    return out


class FlowPulseLive:
    def __init__(self, day: dt.date, out_dir: str = "live", moomoo=None, yhs_client=None,
                 start_hhmm: str = "09:30", until_hhmm: str = "16:00"):
        self.day = day
        self.out_dir = out_dir
        self.moomoo = moomoo
        self.yhs = yhs_client
        self.start_hhmm, self.until_hhmm = start_hhmm, until_hhmm
        self.engine = fp.FlowPulse("SPX")
        self.lock = threading.Lock()
        self.flows: dict = {}          # aggregate_id → Flow
        self.bars: list = []
        self.gex: list = []
        self.last_gex_at = 0.0
        self.n_slices = self.n_events = self.bar_errors = self.gex_errors = self.stale_bars = 0
        self._stop = threading.Event()
        d = day.isoformat()
        self.path = os.path.join(out_dir, f"flow_pulse_{d}.jsonl")
        self.events_path = os.path.join(out_dir, f"flow_pulse_events_{d}.jsonl")
        self.thread = None

    # ------------------------------------------------------------ 数据进来
    def on_flow_rows(self, rows) -> None:
        got = []
        for r in rows:
            f = flow_from_row(r)
            if f is not None:
                got.append((str(r.get("aggregate_id") or id(r)), f))
        if got:
            with self.lock:
                for k, f in got:
                    self.flows[k] = f

    def _flows_upto(self, t: dt.datetime):
        lo = t - dt.timedelta(seconds=KEEP_FLOW_S)
        with self.lock:
            for k in [k for k, f in self.flows.items() if f.time < lo]:
                del self.flows[k]
            return [f for f in self.flows.values() if f.time <= t]

    def refresh_bars(self, now: dt.datetime | None = None) -> None:
        """取最近 12 根 SPX 1 分钟 K 线。最新一根的结束时刻比 now 晚了超过 STALE_BAR_S（例如账户只有延时行情）
        就视为过期：不用这批 K 线（这个时间片会是 WARMING），记日志。"""
        if self.moomoo is None:
            return
        try:
            bars = self.moomoo.spx_bars(12)
        except Exception as e:  # noqa: BLE001
            self.bar_errors += 1
            if self.bar_errors <= 5 or self.bar_errors % 50 == 0:
                log.warning("【Flow Pulse】Moomoo SPX K 线失败（第 %d 次，沿用上一次）：%s", self.bar_errors, e)
            return
        if now is not None and bars:
            lag = (now - (bars[-1].time + dt.timedelta(minutes=1))).total_seconds()
            if lag > STALE_BAR_S:
                self.stale_bars += 1
                if self.stale_bars <= 3 or self.stale_bars % 60 == 0:
                    log.warning("【Flow Pulse】SPX K 线落后 %.0f 秒（第 %d 次；可能只有延时行情），本时间片不计算",
                                lag, self.stale_bars)
                self.bars = []
                return
        self.bars = bars

    def refresh_gex(self, now: dt.datetime) -> None:
        if self.yhs is None or time.monotonic() - self.last_gex_at < GEX_EVERY_S:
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
        _append(self.path, slim(snap))
        for ev in snap.events:
            self.n_events += 1
            _append(self.events_path, ev)
            log.info("【Flow Pulse】%s %s 领先 %d / 对面 %d、%d 道 gate、现价 %.2f（5 分钟 %+.2f 点）",
                     "点火" if ev["state"] == fp.TREND_IGNITION else "反转确认", ev["direction"], ev["lead_score"],
                     ev["opp_score"], ev["aligned_gates"], ev["spot"], ev["spot_move"])
        return snap

    def run(self) -> None:
        from config import et_now
        log.info("【Flow Pulse】新版点火识别（只记录）启动：SPX，K 线 Moomoo，GEX 每 5 分钟，%s–%s ET",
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
                self.refresh_bars(nxt)
                self.refresh_gex(nxt)
                self.tick(nxt)
            except Exception as e:  # noqa: BLE001
                log.warning("【Flow Pulse】时间片 %s 出错：%s", nxt.strftime("%H:%M:%S"), e)
        log.info("【Flow Pulse】%s：%d 个时间片、%d 个事件（K 线失败 %d 次、K 线过期 %d 次、Heatmap 失败 %d 次）→ %s",
                 self.day, self.n_slices, self.n_events, self.bar_errors, self.stale_bars, self.gex_errors, self.path)

    def stop(self) -> None:
        self._stop.set()


def _append(path: str, rec: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def start_background(cfg, day: dt.date, flow_rec, until_hhmm: str = "16:00", out_dir: str = "live"):
    """实盘用：没有 Moomoo 密钥或没有 Flow 采集就不启动（只写一行日志）。"""
    if flow_rec is None:
        log.info("【Flow Pulse】Flow 采集没有启动，今天不跑新版点火识别")
        return None
    try:
        from moomoo_client import MoomooClient
        mm = MoomooClient()
    except Exception as e:  # noqa: BLE001
        log.warning("【Flow Pulse】Moomoo 客户端不可用，今天不跑：%s", e)
        return None
    try:
        from yhs_client import YHSClient
        yc = YHSClient(cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("【Flow Pulse】夜航社客户端不可用（GEX 缺失）：%s", e)
        yc = None
    fpl = FlowPulseLive(day, out_dir=out_dir, moomoo=mm, yhs_client=yc, until_hhmm=until_hhmm)
    flow_rec.listeners.append(fpl.on_flow_rows)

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
    if fpl.thread is not None:
        fpl.thread.join(timeout=timeout_s)
    for p in (fpl.path,):          # 时间片记录压缩（~780 行）；事件文件很小，保持原样
        if os.path.exists(p):
            with open(p, "rb") as f, gzip.open(p + ".gz", "wb") as g:
                g.write(f.read())
            os.remove(p)
