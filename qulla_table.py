"""
qulla_table.py —— 把选股结果画成表格图片推到 Discord（Discord 不支持 Markdown 表格）
====================================================================================
用户 2026-12-30 定：Qullamaggie 选股的推送用表格，不要大段文字。盘中提醒（qulla_alert.py）、收盘名单、盘前 EP 都用这里。

图片宽 550 像素：Discord 桌面版单张图最多显示 550 宽、约 350 高，再大就会缩小看不清，所以一张图约 11 行，多了拆成几张。
画图用本机的 node + Playwright Chromium；画不出来就改发文字版，不会漏推。

表格的格式（盘前任务手写也用这个）：
  {"title": "临近突破", "columns": ["代码", "现价", "注意"], "groups": [{"name": "值得看", "rows": [["ABC", "+12%", "财报超预期"]]}]}
  单元格可以写成 ["+12%", "up"]，颜色有 up 绿 / down 红 / warn 橙 / dim 灰 / bold 加粗。最后一列放文字，会自动换行。

用法：
  python3 qulla_table.py --close reports/qulla_20261229.json [--note 说明.txt] [--push]   # 收盘名单：突破 / 我的跟踪 / 后续表现
  python3 qulla_table.py --spec 盘前.json --note 说明.txt [--push]                         # 任意表格（盘前 EP 用），也能接在 --close 后面
  不加 --push 只把图片写到 --png-dir，用来检查。
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import qulla_setups as qs

log = logging.getLogger("yhs.qulla_table")
WEBHOOK, NAME = "BREAKOUT_SIGNAL_WEBHOOK_URL", "Qullamaggie 选股"
MAX_ROWS = 11                   # [自定] 一张图最多几行（含分组行），再多 Discord 会缩小
CSS = """
*{box-sizing:border-box}body{margin:0;background:#2b2d31;font:14px/1.35 "Inter","Noto Sans CJK SC","Noto Sans SC","PingFang SC","Microsoft YaHei",sans-serif;color:#e6e8eb}
#t{width:550px;padding:10px 10px 8px;background:#2b2d31}h1{font-size:15px;margin:0 0 7px 4px;font-weight:700;color:#fff}h1 small{display:block;font-weight:400;font-size:12px;color:#a5a9b1;margin-top:1px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th{font-size:12px;font-weight:500;color:#a5a9b1;text-align:right;padding:0 6px 4px;white-space:nowrap}
td{padding:4px 6px;text-align:right;white-space:nowrap;border-top:1px solid #3c3f45}th:first-child,td:first-child{text-align:left}td:first-child{font-weight:700;color:#fff}
th:last-child,td.last{text-align:left;padding-left:12px;width:32%}td.last{white-space:normal;font-size:12.5px;line-height:1.3;color:#cdd0d6}
td.last i{font-style:normal;white-space:nowrap}
tr.g td{text-align:left;background:#1e1f22;color:#fff;font-weight:600;font-size:12.5px;padding:4px 6px;border-top:0}tr.w td{text-align:left;white-space:normal;font-weight:400;font-size:12.5px;color:#cdd0d6}
td.up{color:#4fd08a}td.down{color:#ff7b7b}td.warn{color:#ffb84d}td.dim{color:#a5a9b1}td.bold{font-weight:700;color:#fff}
"""
SHOT = """
const {chromium}=require('playwright');const [,, ...f]=process.argv;(async()=>{const b=await chromium.launch();
const p=await b.newPage({viewport:{width:560,height:400},deviceScaleFactor:2});
for(let i=0;i<f.length;i+=2){await p.goto('file://'+f[i]);await p.evaluate(async()=>{await document.fonts.ready;
const t=document.querySelector('#t'),w=t.querySelector('table').offsetWidth+20;if(w>550)t.style.width=w+'px';});await p.locator('#t').screenshot({path:f[i+1]});}
await b.close();})().catch(e=>{console.error(String(e));process.exit(1)});
"""


# ------------------------------------------------------------------------------------------- 画表
def page(t: dict) -> str:
    def cell(c, last):
        txt, cls = (c if isinstance(c, (list, tuple)) else (c, ""))
        txt = html.escape(str(txt))
        if last:                                                  # 短语不从中间断开
            txt = "".join(f"<i>{x}</i>" if len(x) <= 13 else x for x in txt.replace("，", "，\0").split("\0"))
        return f'<td class="{"last " if last else ""}{html.escape(cls)}">{txt}</td>'
    n, body = len(t["columns"]), []
    for g in t["groups"]:
        if g.get("name"):
            body.append(f'<tr class="g"><td colspan="{n}">{html.escape(g["name"])}</td></tr>')
        for r in g["rows"]:
            body.append(f'<tr class="w"><td colspan="{n}">{html.escape(r)}</td></tr>' if isinstance(r, str) else
                        "<tr>" + "".join(cell(c, i == n - 1) for i, c in enumerate(r)) + "</tr>")
    sub = f"<small>{html.escape(t['sub'])}</small>" if t.get("sub") else ""
    head = "".join(f"<th>{html.escape(c)}</th>" for c in t["columns"])
    return f'<!DOCTYPE html><meta charset="utf-8"><style>{CSS}</style><div id="t"><h1>{html.escape(t["title"])}{sub}</h1><table><tr>{head}</tr>{"".join(body)}</table></div>'


def paginate(t: dict, limit: int = MAX_ROWS) -> list[dict]:
    """行数太多就拆成几张图；分组跨页时在下一张重复组名。"""
    pages, cur, n = [], [], 0
    if sum(len(g["rows"]) + (1 if g.get("name") else 0) for g in t["groups"]) <= limit + 2:
        limit += 2                                                # 只多出一两行就不拆
    for g in t["groups"]:
        rows, first = list(g["rows"]), True
        while rows:
            room = limit - n - (1 if g.get("name") else 0)
            if room < min(2, len(rows)) and cur:
                pages, cur, n = pages + [cur], [], 0
                continue
            take, rows = rows[:max(room, 1)], rows[max(room, 1):]
            cur.append({"name": g.get("name") and g["name"] + ("" if first else "（续）"), "rows": take})
            n, first = n + len(take) + (1 if g.get("name") else 0), False
    if cur:
        pages.append(cur)
    return [{**t, "title": t["title"] + (f"（{i + 1}/{len(pages)}）" if len(pages) > 1 else ""), "groups": p} for i, p in enumerate(pages)]


def render(tables: list[dict], out_dir: str) -> list[str]:
    """每张表一张 PNG，返回路径。失败抛异常。"""
    args, pngs = [], []
    for i, t in enumerate(tables):
        f, p = os.path.join(out_dir, f"t{i}.html"), os.path.join(out_dir, f"t{i}.png")
        with open(f, "w") as fh:
            fh.write(page(t))
        args += [f, p]
        pngs.append(p)
    js = os.path.join(out_dir, "shot.js")
    with open(js, "w") as fh:
        fh.write(SHOT)
    subprocess.run(["node", js, *args], check=True, timeout=60, capture_output=True)
    return pngs


def as_text(t: dict) -> str:
    """画不出图时的文字版。"""
    L = [f"**{t['title']}**"]
    for g in t["groups"]:
        L += [f"__{g['name']}__"] if g.get("name") else []
        for r in g["rows"]:
            L.append(r if isinstance(r, str) else "• " + "｜".join(f"{c} {v[0] if isinstance(v, (list, tuple)) else v}" if i else f"**{v[0] if isinstance(v, (list, tuple)) else v}**"
                                                                  for i, (c, v) in enumerate(zip(t["columns"], r))))
    return "\n".join(L)


# ------------------------------------------------------------------------------------------- 推送
def post(url: str, content: str, png: str | None = None, timeout: float = 20.0) -> bool:
    """发一条消息，可带一张图。不在日志里写地址。"""
    bd = uuid.uuid4().hex
    parts = [(b'name="payload_json"', b"application/json", json.dumps({"username": NAME, "content": content[:1900], "allowed_mentions": {"parse": []}}).encode())]
    if png:
        with open(png, "rb") as f:
            parts.append((b'name="files[0]"; filename="table.png"', b"image/png", f.read()))
    body = b"".join(b"--" + bd.encode() + b"\r\nContent-Disposition: form-data; " + d + b"\r\nContent-Type: " + ct + b"\r\n\r\n" + v + b"\r\n" for d, ct, v in parts)
    body += b"--" + bd.encode() + b"--\r\n"
    for attempt in range(3):
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": f"multipart/form-data; boundary={bd}",
            "User-Agent": "DiscordBot (webhook-client, 1.0)"})
        try:
            with urllib.request.urlopen(req, timeout=timeout):
                return True
        except urllib.error.HTTPError as e:
            if e.code != 429:
                log.warning("Discord 推送失败：HTTP %s", e.code)
                return False
            time.sleep(min(float(e.headers.get("Retry-After") or 2), 30) + 0.2)
        except (urllib.error.URLError, OSError) as e:             # 可能已经送达，不重发，免得重复
            log.warning("Discord 推送失败：%s", type(e).__name__)
            return False
    return False


def push(content: str, tables: list[dict], url: str | None = None) -> bool:
    """第一条带说明文字，之后每张图一条（同一条放几张图会被裁成小格）。画图失败改发文字版。"""
    url = os.environ.get(WEBHOOK, "") if url is None else url
    if not url:
        log.warning("没有 %s，没推送", WEBHOOK)
        return False
    pages = [p for t in tables for p in paginate(t)]
    with tempfile.TemporaryDirectory() as d:
        try:
            pngs = render(pages, d) if pages else []
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("表格画不出来，改发文字：%s", type(e).__name__)
            return all([post(url, x) for x in split("\n\n".join([content, *map(as_text, pages)]))])
        if not pngs:
            return post(url, content)
        return all([post(url, content if i == 0 else "", p) for i, p in enumerate(pngs)])


def split(text: str, limit: int = 1900) -> list[str]:
    """按行拆开，Discord 单条上限 2000 字。"""
    out = [""]
    for ln in text.split("\n"):
        ln = ln[:limit]
        if len(out[-1]) + len(ln) + 1 > limit:
            out.append("")
        out[-1] += ("\n" if out[-1] else "") + ln
    return [x for x in out if x.strip()]


# ------------------------------------------------------------------------------------------- 收盘名单
def money(x: float) -> str:
    return f"{x:.2f}" if x >= 1 else f"{x:.4f}"


def signed(x: float | None, d: int = 1) -> tuple[str, str]:
    return ("—", "dim") if x is None else (f"{x:+.{d}%}", "up" if x > 0 else "down" if x < 0 else "")


def day_text(iso: str) -> str:
    return f"{int(iso[5:7])}/{int(iso[8:10])}"


def tags(p: dict) -> str:
    """备注压成几个短词，放得进一列；完整的在网页和 md 里。"""
    out = []
    if p["metrics"].get("base_len") and p["metrics"]["base_len"] < qs.P.bo_base_min:
        out.append(f"平台太短（{p['metrics']['base_len']} 天）")
    if p.get("chg1") is not None and p["chg1"] > p["metrics"]["adr"]:
        out.append(f"今天已涨 {p['chg1']:.1%}，不追")
    if p["status"] == "triggered" and p["metrics"].get("rvol") is not None:
        out.append(qs.volume_text(p["metrics"]["rvol"]))
    out.append(f"财报 {day_text(p['next_earnings'])}" if p.get("next_earnings") else "财报日未知")
    if any("并购" in n for n in p["notes"]):
        out.append("有并购消息，先核实")
    return "，".join(out)


def close_tables(js: dict) -> list[dict]:
    """收盘扫描的 json → 三张表：突破名单、我的跟踪、后续表现。"""
    rank = lambda p: f"{max(min(p['leader'].values()), 0.1):.1f}%" if p["leader"] else "—"   # noqa: E731
    bo = [p for p in js["picks"] if p["setup"] == "breakout"]

    def row(p):
        m = p["metrics"]
        gap = m["pivot"] / m["close"] - 1
        return [p["code"], money(m["close"]), money(m["pivot"]), f"{gap:.1%}" if gap > 0 else ("已过", "up"), rank(p), signed(p["rs"], 0), tags(p)]
    ready = [p for p in bo if p["status"] == "ready"]
    ready.sort(key=lambda p: p["metrics"]["pivot"] / p["metrics"]["close"])
    build = [p for p in bo if p["status"] == "building"]
    long = [p for p in build if p["metrics"]["base_len"] >= qs.P.bo_base_min]
    short = [p["code"] for p in build if p not in long]
    groups = [("已突破", [row(p) for p in bo if p["status"] == "triggered"]), ("临近突破（按距离排）", [row(p) for p in ready]),
              ("构筑中，平台够长但离得远", [row(p) for p in long]), (f"构筑中，平台不到 2 周（{len(short)}）", ["、".join(short)] if short else [])]
    out = [{"title": "突破名单", "sub": "还差 = 离突破位多远；排名 = 涨幅排名；抗跌 = QQQ 上次回撤时它的涨跌",
            "columns": ["代码", "现价", "突破位", "还差", "排名", "抗跌", "注意"], "groups": [{"name": n, "rows": r} for n, r in groups if r]}]
    if not bo:
        out = []
    if nar := sorted((p for p in ready + build if p["metrics"].get("narrow")), key=lambda p: p["metrics"]["narrow"] / p["metrics"]["close"]):
        out.append({"title": "窄区突破位", "sub": "近 3 天又窄又缩量的，另加一个更低的突破位，单独统计；3 天量 = 占 50 日均量的比例",
                    "columns": ["代码", "现价", "窄区位", "还差", "原突破位", "3 天振幅", "3 天量", "平台"], "groups": [{"rows": [
                        [p["code"], money(m["close"]), (money(m["narrow"]), "bold"), f"{m['narrow'] / m['close'] - 1:.1%}", money(m["pivot"]),
                         f"{m['narrow_rng']:.1%}", f"{m['narrow_vol']:.0%}", f"{m['base_len']} 天" + ("，太短" if m["base_len"] < qs.P.bo_base_min else "")]
                        for p in nar for m in [p["metrics"]]]}]})
    rows = []
    for w in js["watch"]:
        m = w["metrics"]
        if not m:
            rows.append([w["code"], "—", "—", "—", "—", w["label"]])
            continue
        c = m["close"]
        rows.append([w["code"], money(c), signed(m["chg1"]), money(m["high"]), signed(c / m["sma10"] - 1) if m.get("sma10") else "—",
                     w["label"].replace("未成形：", "") + ("（新）" if any(n.startswith("昨天：") for n in w["notes"]) else "")])
    rows.sort(key=lambda r: -float(r[2][0].strip("%")) if isinstance(r[2], tuple) and r[2][0] != "—" else 99)
    if rows:
        out.append({"title": "我的跟踪", "sub": "按今天涨跌排；（新）= 状态和昨天不同", "columns": ["代码", "现价", "今天", "近期高点", "离 10 日线", "状态"], "groups": [{"rows": rows}]})
    perf = js.get("perf") or {}
    if perf.get("rows"):
        out.append({"title": "名单后续表现", "sub": "按他的打法量，没算手续费", "columns": ["代码", "进场日", "进场价", "止损", "现价/离场", "涨跌", "状态"], "groups": [{"rows": [
            [t["code"].replace("US.", "") + ("（窄）" if t.get("kind") == "narrow" else ""), f"{t['trade_day'] // 100 % 100}/{t['trade_day'] % 100}", money(t["entry"]), money(t["stop"]), money(t["last"]), signed(t["pct"]),
             f"{t['why'] or '还拿着'}（{t['r']:+.2f}R）"] for t in perf["rows"]]}]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="选股结果画成表格推到 Discord")
    ap.add_argument("--close", metavar="JSON", help="收盘扫描写的 reports/qulla_<日期>.json")
    ap.add_argument("--spec", metavar="JSON", help="自己写的表格：一个表或一组表；和 --close 一起用时接在后面")
    ap.add_argument("--note", metavar="TXT", help="表格上面的说明文字")
    ap.add_argument("--push", action="store_true", help=f"推到 {WEBHOOK} 的频道")
    ap.add_argument("--png-dir", help="不推送时图片写到哪里")
    a = ap.parse_args(argv)
    if not (a.close or a.spec):
        ap.error("--close 和 --spec 至少给一个")
    tables = []
    if a.close:
        with open(a.close) as f:
            tables += close_tables(json.load(f))
    if a.spec:
        with open(a.spec) as f:
            js = json.load(f)
        tables += js if isinstance(js, list) else [js]
    note = open(a.note).read().strip() if a.note else ""
    if a.push:
        ok = push(note, tables)
        print("已推送 Discord" if ok else "Discord 推送失败")
        return 0 if ok else 4
    if a.png_dir:
        os.makedirs(a.png_dir, exist_ok=True)
        print("\n".join(render([p for t in tables for p in paginate(t)], a.png_dir)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
