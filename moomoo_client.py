"""
moomoo_client.py —— Moomoo OpenAPI（webapi.moomoo.com）行情客户端：AppKey 签名 + 1 分钟 K 线
==========================================================================================
用户 12/21 定：新版 Flow Pulse 的 SPX 现价 / 1 分钟 K 线从 Moomoo 取（夜航社 /v1/stocks/ohlc 不支持指数）。

* 认证：传统 AppKey 签名（文档 api/overview/getting-started.md）。密钥只从环境变量读：
    MOOMOO_APP_KEY      —— dashboard 上的 AppKey ID（放 X-Api-Key）
    MOOMOO_PRIVATE_KEY  —— 对应私钥：完整 PEM，或只有中间那串 base64（单行也行）；Ed25519 或 RSA 自动识别
  不打印、不落盘、不写日志。
* 签名原文：f"{timestamp_ms}\\n{METHOD}\\n{path}\\n{query}\\n{body_sha256_hex 或空}"
  Ed25519 直接签原文；RSA-SHA256 用 PKCS#1 v1.5。签名 base64 后放 Authorization（不加 Bearer）。
  X-Timestamp = 同一个毫秒时间戳（与服务端相差 > 5 秒会被拒，-12006）；X-Nonce = 随机 [A-Za-z0-9_-]{1,64}。
* K 线：GET /api/v1.0/quote/{symbol}/cur-kline?num=&ktype=1&autype=0；SPX 代码 US..SPX。
  time_key 是毫秒时间戳。12/18 实测最后一根 time_key = 16:00:00 ET，说明标的是 bar 的结束时刻（15:59–16:00 这一分钟），
  转成 flow_pulse.Bar 时按 开始 = time_key − 60 秒。
* 限频：每 IP 行情类 100 次 / 分钟；ret_code −11 或 HTTP 429 时按 Retry-After / 指数退避重试。
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import logging
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("yhs.moomoo")

BASE_URL = "https://webapi.moomoo.com"
SPX = "US..SPX"
_NONCE_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class MoomooError(RuntimeError):
    def __init__(self, msg: str, http: int | None = None, ret_code: int | None = None):
        super().__init__(msg)
        self.http, self.ret_code = http, ret_code


# ------------------------------------------------------------------------------------------- 签名
def string_to_sign(ts_ms: int | str, method: str, path: str, query: str = "", body: bytes | None = None) -> str:
    body_part = hashlib.sha256(body).hexdigest() if body else ""
    return f"{ts_ms}\n{method.upper()}\n{path}\n{query}\n{body_part}"


def load_private_key(text: str):
    """完整 PEM，或只有 base64 正文（PKCS#8 / 传统 RSA 都试）。返回 cryptography 私钥对象。"""
    from cryptography.hazmat.primitives import serialization
    t = (text or "").strip().replace("\\n", "\n")
    if not t:
        raise MoomooError("MOOMOO_PRIVATE_KEY 为空")
    if "-----BEGIN" in t:
        return serialization.load_pem_private_key(t.encode(), password=None)
    body = re.sub(r"\s+", "", t)
    der = base64.b64decode(body + "=" * (-len(body) % 4))
    try:
        return serialization.load_der_private_key(der, password=None)
    except ValueError:
        pass
    for label in ("PRIVATE KEY", "RSA PRIVATE KEY"):
        pem = f"-----BEGIN {label}-----\n" + "\n".join(body[i:i + 64] for i in range(0, len(body), 64)) + f"\n-----END {label}-----\n"
        try:
            return serialization.load_pem_private_key(pem.encode(), password=None)
        except ValueError:
            continue
    raise MoomooError("MOOMOO_PRIVATE_KEY 读不出来（不是 Ed25519 / RSA 私钥？）")


def sign(key, message: str) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
    data = message.encode()
    if isinstance(key, ed25519.Ed25519PrivateKey):
        sig = key.sign(data)
    elif isinstance(key, rsa.RSAPrivateKey):
        sig = key.sign(data, padding.PKCS1v15(), hashes.SHA256())
    else:
        raise MoomooError(f"不支持的私钥类型：{type(key).__name__}（只支持 Ed25519 / RSA）")
    return base64.b64encode(sig).decode()


def new_nonce() -> str:
    n = secrets.token_urlsafe(24)[:32]
    assert _NONCE_OK.match(n)
    return n


# ------------------------------------------------------------------------------------------- 客户端
class MoomooClient:
    def __init__(self, app_key: str | None = None, private_key: str | None = None, base_url: str = BASE_URL,
                 timeout: float = 15.0, max_retries: int = 4):
        self.app_key = app_key if app_key is not None else os.environ.get("MOOMOO_APP_KEY", "")
        pk = private_key if private_key is not None else os.environ.get("MOOMOO_PRIVATE_KEY", "")
        if not self.app_key:
            raise MoomooError("没有 MOOMOO_APP_KEY（在云端环境设置里加环境变量，新会话生效）")
        self._key = load_private_key(pk)
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.clock_offset_ms = 0          # 服务端时间 − 本机时间（sync_clock() 更新）
        self.calls = 0

    def headers(self, method: str, path: str, query: str = "", body: bytes | None = None) -> dict:
        ts = int(time.time() * 1000) + self.clock_offset_ms
        return {"X-Api-Key": self.app_key, "X-Timestamp": str(ts), "X-Nonce": new_nonce(),
                "Authorization": sign(self._key, string_to_sign(ts, method, path, query, body)),
                "Accept": "application/json"}

    def _open(self, req):
        return urllib.request.urlopen(req, timeout=self.timeout)

    def get(self, path: str, params: dict | None = None, signed: bool = True) -> dict:
        query = urllib.parse.urlencode([(k, v) for k, v in (params or {}).items() if v is not None])
        return self._request("GET", path, query, None, signed)

    def post(self, path: str, obj: dict) -> dict:
        """JSON 请求体的 POST（全市场筛选 /quote/stock-screen 用）。只用于行情查询，不下单。"""
        return self._request("POST", path, "", json.dumps(obj, separators=(",", ":")).encode(), True)

    def _request(self, method: str, path: str, query: str, body: bytes | None, signed: bool) -> dict:
        url = self.base_url + path + (("?" + query) if query else "")
        delay = 1.0
        for attempt in range(self.max_retries + 1):
            hdr = self.headers(method, path, query, body) if signed else {"Accept": "application/json"}
            if body is not None:
                hdr["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=hdr, method=method)
            self.calls += 1
            try:
                with self._open(req) as r:
                    payload = json.loads(r.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                try:
                    payload = json.loads(e.read().decode() or "{}")
                except Exception:   # noqa: BLE001
                    payload = {}
                code = payload.get("code", payload.get("ret_code"))
                if e.code == 429 and attempt < self.max_retries:
                    time.sleep(_retry_after(e.headers, delay)); delay *= 2
                    continue
                raise MoomooError(f"HTTP {e.code} code={code} {path}", http=e.code, ret_code=code) from None
            rc = payload.get("ret_code", 0)
            if rc == -11 and attempt < self.max_retries:        # 业务限频：HTTP 200 + ret_code −11
                time.sleep(delay); delay *= 2
                continue
            if rc not in (0, None):
                raise MoomooError(f"ret_code={rc} {payload.get('ret_msg', '')} {path}", http=200, ret_code=rc)
            return payload
        raise MoomooError(f"重试 {self.max_retries} 次仍被限频：{path}")

    def sync_clock(self) -> int:
        """用 /api/v1.0/server-time 校正本机时钟偏差（签名时间戳差 > 5 秒会被拒）。返回偏差毫秒。"""
        before = time.time() * 1000
        p = self.get("/api/v1.0/server-time", signed=True)
        after = time.time() * 1000
        srv = float((p.get("data") or p).get("server_time_ms"))
        self.clock_offset_ms = int(srv - (before + after) / 2)
        return self.clock_offset_ms

    def cur_kline(self, symbol: str = SPX, num: int = 10, ktype: int = 1, autype: int = 0) -> list[dict]:
        p = self.get(f"/api/v1.0/quote/{symbol}/cur-kline", {"num": num, "ktype": ktype, "autype": autype})
        return list((p.get("data") or {}).get("kline_list") or [])

    def spx_bars(self, num: int = 12):
        """最近 num 根 SPX 1 分钟 K 线 → flow_pulse.Bar（开始时刻）。"""
        return to_bars(self.cur_kline(SPX, num=num, ktype=1, autype=0))


def _retry_after(headers, default: float) -> float:
    try:
        return max(0.5, float(headers.get("Retry-After")))
    except (TypeError, ValueError):
        return default


def to_bars(kline_list, minutes: int = 1):
    """Moomoo 的 time_key 是 bar 结束时刻（毫秒）→ flow_pulse.Bar(time = 开始时刻)。按时间升序、去重。"""
    from flow_pulse import Bar
    out = {}
    for k in kline_list:
        end = dt.datetime.fromtimestamp(int(k["time_key"]) / 1000, dt.timezone.utc)
        start = end - dt.timedelta(minutes=minutes)
        out[start] = Bar(time=start, close=float(k["close_price"]), high=float(k["high_price"]), low=float(k["low_price"]))
    return [out[t] for t in sorted(out)]


if __name__ == "__main__":   # 连通性自检：python3 moomoo_client.py（不打印密钥）
    logging.basicConfig(level=logging.INFO)
    c = MoomooClient()
    print("时钟偏差 ms：", c.sync_clock())
    for b in c.spx_bars(5):
        print(b.time.astimezone(dt.timezone(dt.timedelta(hours=-5))).strftime("%m-%d %H:%M"), b.close, b.high, b.low)
    print("调用次数：", c.calls)
