"""Moomoo 客户端（moomoo_client.py）：签名原文、Ed25519 / RSA 签名、私钥读取、K 线时间换算、请求头、限频重试。不联网。
python3 -m unittest tests.test_moomoo_client -v"""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.hazmat.primitives import hashes, serialization   # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa   # noqa: E402

import moomoo_client as mc   # noqa: E402


def ed_pem():
    k = ed25519.Ed25519PrivateKey.generate()
    return k, k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode()


def rsa_pem(fmt=serialization.PrivateFormat.PKCS8):
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k, k.private_bytes(serialization.Encoding.PEM, fmt, serialization.NoEncryption()).decode()


def body_only(pem: str) -> str:
    return "".join(l for l in pem.strip().splitlines() if not l.startswith("-----"))


class StringToSignTest(unittest.TestCase):
    def test_doc_example(self):
        s = mc.string_to_sign(1782357937000, "get", "/api/v1.0/quote/trading-days",
                              "market=HK&start=2025-12-22&end=2025-12-26")
        self.assertEqual(s, "1782357937000\nGET\n/api/v1.0/quote/trading-days\nmarket=HK&start=2025-12-22&end=2025-12-26\n")

    def test_empty_query_keeps_newlines(self):
        self.assertEqual(mc.string_to_sign(1, "GET", "/p"), "1\nGET\n/p\n\n")

    def test_body_hash(self):
        body = b'{"a":1}'
        import hashlib
        self.assertEqual(mc.string_to_sign(1, "POST", "/p", "", body), "1\nPOST\n/p\n\n" + hashlib.sha256(body).hexdigest())


class KeyAndSignTest(unittest.TestCase):
    def test_ed25519_pem_and_body_only(self):
        k, pem = ed_pem()
        msg = "1\nGET\n/p\n\n"
        for text in (pem, body_only(pem), pem.replace("\n", "\\n")):
            key = mc.load_private_key(text)
            sig = base64.b64decode(mc.sign(key, msg))
            k.public_key().verify(sig, msg.encode())      # 不抛错即验签通过

    def test_rsa_pkcs1v15_sha256(self):
        for fmt in (serialization.PrivateFormat.PKCS8, serialization.PrivateFormat.TraditionalOpenSSL):
            k, pem = rsa_pem(fmt)
            msg = "1\nGET\n/p\nnum=1\n"
            for text in (pem, body_only(pem)):
                sig = base64.b64decode(mc.sign(mc.load_private_key(text), msg))
                k.public_key().verify(sig, msg.encode(), padding.PKCS1v15(), hashes.SHA256())

    def test_bad_key(self):
        with self.assertRaises(mc.MoomooError):
            mc.load_private_key("")
        with self.assertRaises(Exception):
            mc.load_private_key("not-a-key")

    def test_nonce(self):
        n = {mc.new_nonce() for _ in range(50)}
        self.assertEqual(len(n), 50)
        self.assertTrue(all(mc._NONCE_OK.match(x) for x in n))


class FakeResp:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.k, pem = ed_pem()
        self.c = mc.MoomooClient(app_key="APPKEY-ID", private_key=pem, max_retries=2)

    def test_missing_app_key(self):
        with mock.patch.dict(os.environ, {"MOOMOO_APP_KEY": ""}, clear=False):
            with self.assertRaises(mc.MoomooError):
                mc.MoomooClient(private_key=ed_pem()[1])

    def test_request_headers_and_signature(self):
        seen = {}

        def fake_open(req):
            seen["url"] = req.full_url
            seen["h"] = {k.lower(): v for k, v in req.header_items()}
            return FakeResp({"ret_code": 0, "data": {"kline_list": []}})

        self.c._open = fake_open
        self.c.cur_kline("US..SPX", num=3)
        h = seen["h"]
        self.assertEqual(h["x-api-key"], "APPKEY-ID")
        self.assertFalse(h["authorization"].startswith("Bearer"))
        self.assertTrue(mc._NONCE_OK.match(h["x-nonce"]))
        path, query = "/api/v1.0/quote/US..SPX/cur-kline", "num=3&ktype=1&autype=0"
        self.assertEqual(seen["url"], mc.BASE_URL + path + "?" + query)
        msg = mc.string_to_sign(h["x-timestamp"], "GET", path, query)
        self.k.public_key().verify(base64.b64decode(h["authorization"]), msg.encode())

    def test_clock_offset_applied(self):
        self.c.clock_offset_ms = 10_000
        with mock.patch("time.time", return_value=1000.0):
            h = self.c.headers("GET", "/p")
        self.assertEqual(h["X-Timestamp"], str(1_000_000 + 10_000))

    def test_rate_limit_retry(self):
        calls = []

        def fake_open(req):
            calls.append(1)
            return FakeResp({"ret_code": -11, "ret_msg": "rate_limited"} if len(calls) < 2 else {"ret_code": 0, "data": {}})

        self.c._open = fake_open
        with mock.patch("time.sleep"):
            self.c.get("/p")
        self.assertEqual(len(calls), 2)

    def test_http_429_then_ok_and_401_raises(self):
        seq = []

        def fake_open(req):
            seq.append(1)
            if len(seq) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "x", {"Retry-After": "1"}, io.BytesIO(b"{}"))
            return FakeResp({"ret_code": 0})

        self.c._open = fake_open
        with mock.patch("time.sleep"):
            self.c.get("/p")
        self.assertEqual(len(seq), 2)

        def deny(req):
            raise urllib.error.HTTPError(req.full_url, 401, "x", {}, io.BytesIO(b'{"code":-12006}'))

        self.c._open = deny
        with self.assertRaises(mc.MoomooError) as cm:
            self.c.get("/p")
        self.assertEqual((cm.exception.http, cm.exception.ret_code), (401, -12006))
        self.assertNotIn("APPKEY-ID", str(cm.exception))

    def test_error_ret_code(self):
        self.c._open = lambda req: FakeResp({"ret_code": -9, "ret_msg": "permission_denied"})
        with self.assertRaises(mc.MoomooError) as cm:
            self.c.get("/p")
        self.assertEqual(cm.exception.ret_code, -9)


class BarsTest(unittest.TestCase):
    def test_time_key_is_bar_end(self):
        # 12/18 实测：最后一根 time_key 1797627600000 = 2026-12-18 21:00 UTC = 16:00 ET（15:59–16:00 这一分钟）
        kl = [{"time_key": 1797627600000, "close_price": 7301.33, "high_price": 7304.9, "low_price": 7300.56},
              {"time_key": 1797627540000, "close_price": 7302.73, "high_price": 7302.81, "low_price": 7297.4},
              {"time_key": 1797627540000, "close_price": 7302.73, "high_price": 7302.81, "low_price": 7297.4}]
        bars = mc.to_bars(kl)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[-1].time, dt.datetime(2026, 12, 18, 20, 59, tzinfo=dt.timezone.utc))
        self.assertEqual((bars[-1].close, bars[-1].high, bars[-1].low), (7301.33, 7304.9, 7300.56))
        self.assertLess(bars[0].time, bars[1].time)


if __name__ == "__main__":
    unittest.main()
