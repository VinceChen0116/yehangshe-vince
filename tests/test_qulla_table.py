"""qulla_table.py：表格拆页、文字备用版、收盘名单、发图。"""
from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import qulla_table as qt   # noqa: E402

URL = "https://discord.test/api/webhooks/1/secret-token"


def tbl(*sizes, named=True) -> dict:
    return {"title": "表", "columns": ["代码", "注意"], "groups": [{"name": f"组{i}" if named else "", "rows": [[f"{i}-{j}", "x"] for j in range(n)]} for i, n in enumerate(sizes)]}


def rows(pages) -> list:
    return [r[0] for p in pages for g in p["groups"] for r in g["rows"]]


class PaginateTest(unittest.TestCase):
    def test_small_table_stays_whole(self):
        for t in (tbl(11, named=False), tbl(13, named=False), tbl(4, 2, 4)):      # 只多一两行不拆
            self.assertEqual(len(qt.paginate(t)), 1)
        self.assertEqual(qt.paginate(tbl(3))[0]["title"], "表")

    def test_split_keeps_every_row_in_order(self):
        for sizes in ((40,), (9, 9, 9), (1, 30, 1), (2,) * 12):
            t = tbl(*sizes)
            pages = qt.paginate(t)
            self.assertEqual(rows(pages), rows([t]))
            self.assertTrue(len(pages) > 1 and all(sum(len(g["rows"]) + 1 for g in p["groups"]) <= qt.MAX_ROWS + 2 for p in pages))
        self.assertEqual([p["title"] for p in qt.paginate(tbl(20))], ["表（1/2）", "表（2/2）"])
        self.assertEqual(qt.paginate(tbl(20))[1]["groups"][0]["name"], "组0（续）")

    def test_empty(self):
        self.assertEqual(qt.paginate(tbl()), [])


class PageTest(unittest.TestCase):
    def test_escape_and_color(self):
        h = qt.page({"title": "<b>", "columns": ["代码", "注意"], "groups": [{"name": "", "rows": [["A&B", ("+1%", "up")], "整行文字"]}]})
        for part in ("&lt;b&gt;", "A&amp;B", 'class="last up"', 'colspan="2">整行文字'):
            self.assertIn(part, h)

    def test_text_version_has_everything(self):
        t = qt.as_text({"title": "表", "columns": ["代码", "现价"], "groups": [{"name": "组", "rows": [["A", ("1.00", "up")], "整行"]}]})
        self.assertEqual(t, "**表**\n__组__\n• **A**｜现价 1.00\n整行")

    def test_split(self):
        text = "\n".join(f"第 {i} 行" + "字" * 90 for i in range(60))
        parts = qt.split(text)
        self.assertTrue(len(parts) > 1 and all(len(p) <= 1900 for p in parts))
        self.assertEqual("\n".join(parts), text)


class CloseTest(unittest.TestCase):
    def test_close_tables(self):
        def pick(code, status, close, pivot, n=12, chg=0.01, **kw):
            return {"code": code, "setup": "breakout", "status": status, "metrics": {"close": close, "pivot": pivot, "adr": 0.05, "base_len": n},
                    "leader": {"1 月": 0.04, "3 月": 2.5}, "rs": -0.1, "chg1": chg, "next_earnings": "2027-02-05", "notes": [], **kw}
        m = {"close": 10.0, "chg1": 0.02, "high": 11.0, "sma10": 9.0}
        js = {"picks": [pick("T", "triggered", 10, 9.9), pick("FAR", "ready", 10, 10.4), pick("NEAR", "ready", 10, 10.1, chg=0.08, next_earnings=None),
                        pick("LONG", "building", 10, 11), pick("SHORT", "building", 10, 11, n=5), {**pick("E", "new", 10, 9), "setup": "ep"}],
              "watch": [{"code": "W", "label": "未成形：没有平台", "metrics": m, "notes": ["昨天：突破·构筑中"]}, {"code": "UP", "label": "突破·构筑中", "metrics": {**m, "chg1": 0.05}, "notes": []},
                        {"code": "N", "label": "没有当天日线，没检测", "metrics": None, "notes": []}],
              "perf": {"rows": [{"code": "US.Q", "trade_day": 20261229, "entry": 247.76, "stop": 241.35, "last": 247.11, "pct": -0.0026, "why": None, "r": -0.1}]}}
        js["picks"][1]["metrics"].update(narrow=10.2, narrow_rng=0.04, narrow_vol=0.5)
        js["picks"][0]["metrics"]["rvol"] = 0.7
        bo, nar, watch, perf = qt.close_tables(js)
        self.assertEqual(nar["groups"][0]["rows"], [["FAR", "10.00", ("10.20", "bold"), "2.0%", "10.40", "4.0%", "50%", "12 天"]])
        self.assertEqual([[r if isinstance(r, str) else r[0] for r in g["rows"]] for g in bo["groups"]], [["T"], ["NEAR", "FAR"], ["LONG"], ["SHORT"]])
        self.assertEqual(bo["groups"][0]["rows"][0], ["T", "10.00", "9.90", ("已过", "up"), "0.1%", ("-10%", "down"), "没放量（0.7 倍），财报 2/5"])
        self.assertEqual(bo["groups"][1]["rows"][0][-1], "今天已涨 8.0%，不追，财报日未知")
        self.assertEqual([(r[0], r[-1]) for r in watch["groups"][0]["rows"]], [("UP", "突破·构筑中"), ("W", "没有平台（新）"), ("N", "没有当天日线，没检测")])
        self.assertEqual(perf["groups"][0]["rows"][0], ["Q", "12/29", "247.76", "241.35", "247.11", ("-0.3%", "down"), "还拿着（-0.10R）"])
        for t in (bo, nar, watch, perf):
            self.assertTrue(all(isinstance(r, str) or len(r) == len(t["columns"]) for g in t["groups"] for r in g["rows"]))
        self.assertEqual(qt.close_tables({"picks": [], "watch": []}), [])


class PushTest(unittest.TestCase):
    def setUp(self):
        self.sent = []

    def opener(self, *errors):
        errs = list(errors)

        def go(req, timeout):
            self.sent.append(req)
            if errs and (e := errs.pop(0)):
                raise e
            return io.BytesIO(b"{}")
        return mock.patch("urllib.request.urlopen", go)

    def test_note_with_first_image_then_one_per_message(self):
        def fake(tables, d):
            out = [os.path.join(d, f"{i}.png") for i in range(len(tables))]
            for p in out:
                with open(p, "wb") as f:
                    f.write(b"PNG" + p[-5:].encode())
            return out
        with mock.patch.object(qt, "render", fake), self.opener():
            self.assertTrue(qt.push("说明", [tbl(20), tbl(2)], URL))
        self.assertEqual(len(self.sent), 3)
        self.assertEqual([re.search(rb'"content": "(.*?)"', r.data)[1] for r in self.sent], ["说明".encode("unicode_escape"), b"", b""])
        self.assertTrue(all(b"PNG" in r.data and b'filename="table.png"' in r.data for r in self.sent))

    def test_render_failure_falls_back_to_text(self):
        for e in (FileNotFoundError("node"), subprocess.CalledProcessError(1, "node"), subprocess.TimeoutExpired("node", 60)):
            self.sent.clear()
            with mock.patch.object(qt, "render", side_effect=e), self.opener(), self.assertLogs("yhs.qulla_table", "WARNING"):
                self.assertTrue(qt.push("说明", [tbl(2)], URL))
            self.assertEqual(len(self.sent), 1)
            self.assertIn("0-0", self.sent[0].data.decode("unicode_escape", "ignore"))

    def test_failure_is_reported_without_leaking_the_url(self):
        err = urllib.error.HTTPError(URL, 404, "x", {}, None)
        with self.opener(err), self.assertLogs("yhs.qulla_table", "WARNING") as cm:
            self.assertFalse(qt.push("说明", [], URL))
        self.assertNotIn("secret-token", "".join(cm.output))
        self.assertEqual(len(self.sent), 1)                       # 不重发，免得重复
        with mock.patch.dict(os.environ, {qt.WEBHOOK: ""}), self.assertLogs("yhs.qulla_table", "WARNING"):
            self.assertFalse(qt.push("说明", []))

    def test_rate_limit_retries(self):
        with self.opener(urllib.error.HTTPError(URL, 429, "x", {"Retry-After": "0"}, None)), mock.patch("time.sleep"):
            self.assertTrue(qt.push("说明", [], URL))
        self.assertEqual(len(self.sent), 2)


class RenderTest(unittest.TestCase):
    def test_real_png(self):
        with tempfile.TemporaryDirectory() as d:
            try:
                p, = qt.render([tbl(3)], d)
            except (OSError, subprocess.SubprocessError):
                self.skipTest("本机没有 node / Playwright")
            with open(p, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
