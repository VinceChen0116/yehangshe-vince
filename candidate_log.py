"""
candidate_log.py —— baseline 候选淘汰记录（只记录，不影响开仓；2026-11-30 用户要求）
=====================================================================================
每轮 Heatmap 扫描里，B 账户每只没持仓的标的都会过一遍结构判定（悬崖 / 跳板 / 逼空），这里把结果逐条落盘：
  * outcome = signal       出信号（评分 ≥ 55）；后面 flush 再记一条 opened / skipped / exec_rejected
  * outcome = no_signal    没出信号；reasons 列出每个结构没通过的原因（几何否决、评分不足、日内衰竭拦截……）
  * outcome = blocked      开仓门槛挡下（已有持仓 / 当日 2 笔 / 平仓冷却 / 15:00 后 / 半日市 12:00 后），没去判结构
  * outcome = stale        快照过时，不出信号
实盘边跑边写 yhs_data/candidates/<日期>.jsonl（崩溃不丢），收盘压缩成 live/candidates_<日期>.jsonl.gz 随日志提交。
回补历史日：candidates_replay.py。统计：python3 candidate_log.py live/candidates_<日期>.jsonl.gz
时间口径：frame = Heatmap 快照标记 T（T..T+5 这一段），at = 实际判定时刻（T+5 之后）。
"""
from __future__ import annotations

import collections
import gzip
import json
import os
import re
import sys
import threading

STRUCT_NAMES = ("悬崖", "跳板", "逼空", "雪崩")


class CandidateLog:
    def __init__(self, day, data_dir: str = "yhs_data", out_dir: str = "live", source: str = "live",
                 account: str = "B", fresh: bool = False):
        self.day = day
        self.source, self.account = source, account
        self.raw = os.path.join(data_dir, "candidates", f"{day.isoformat()}{'' if source == 'live' else '_' + source}.jsonl")
        self.out = os.path.join(out_dir, f"candidates_{day.isoformat()}.jsonl.gz")
        os.makedirs(os.path.dirname(self.raw), exist_ok=True)
        if fresh and os.path.exists(self.raw):
            os.remove(self.raw)
        self._f = open(self.raw, "a", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()
        self.n = 0

    def write(self, rec: dict) -> None:
        rec = {"src": self.source, "acct": self.account, **rec}
        with self._lock:
            self._f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.n += 1

    def finish(self) -> str | None:
        """关闭并压缩到 live/；返回输出路径（没有记录时返回 None）。"""
        with self._lock:
            self._f.close()
        if not os.path.exists(self.raw) or os.path.getsize(self.raw) == 0:
            return None
        os.makedirs(os.path.dirname(self.out) or ".", exist_ok=True)
        tmp = self.out + ".tmp"
        with open(self.raw, "rb") as src, gzip.open(tmp, "wb") as dst:
            dst.write(src.read())
        os.replace(tmp, self.out)
        return self.out


def split_reason(r: str) -> tuple[str, str]:
    """'悬崖：上方没有显著正节点（天花板）' → ('悬崖', '上方没有显著正节点（天花板）')。"""
    head, sep, rest = r.partition("：")
    return (head, rest) if sep and head in STRUCT_NAMES else ("", r)


def reason_key(why: str) -> str:
    """把原因里的数字、括号里的细节去掉，便于按"哪条过滤"归类统计。"""
    why = why.split("（")[0] if why.startswith("几何与触发通过但评分") else why
    why = re.sub(r"[-+−]?\d+(\.\d+)?[%M]?", "#", why)
    return why.strip()[:60]


def is_near_miss(why: str) -> bool:
    """差一点就开：几何与触发都过了、只差评分，或者被日内衰竭拦下。"""
    return why.startswith("几何与触发通过但评分") or why.startswith("日内衰竭拦截")


def summarize(path: str) -> str:
    rows = []
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                rows.append(json.loads(line))
    out = collections.Counter(r["outcome"] for r in rows)
    by_struct: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    near = []
    for r in rows:
        if r["outcome"] != "no_signal":
            continue
        for x in r.get("reasons") or []:
            s, why = split_reason(x)
            by_struct[s or "其他"][reason_key(why)] += 1
            if is_near_miss(why):
                near.append(r)
    lines = [f"{path}：共 {len(rows)} 条（" + "，".join(f"{k} {v}" for k, v in out.most_common()) + "）"]
    for s in list(STRUCT_NAMES) + ["其他"]:
        c = by_struct.get(s)
        if not c:
            continue
        lines.append(f"\n【{s}】没通过的原因（次数）：")
        lines += [f"  {n:5d}  {k}" for k, n in c.most_common(12)]
    seen = set()
    lines.append("\n【差一点就开（几何与触发通过但评分不足 / 日内衰竭拦截）】")
    for r in near:
        k = (r["ticker"], r["frame"])
        if k in seen:
            continue
        seen.add(k)
        lines.append(f"  {r['frame']} {r['ticker']:<6} " + "；".join(x for x in r["reasons"] if is_near_miss(split_reason(x)[1]))[:300])
    sig = [r for r in rows if r["outcome"] in ("opened", "skipped", "exec_rejected")]
    if sig:
        lines.append("\n【出了信号的】")
        lines += [f"  {r['at']} {r['ticker']:<6} {r['outcome']} {r.get('why', '')}" for r in sig]
    return "\n".join(lines)


if __name__ == "__main__":
    for p in sys.argv[1:]:
        print(summarize(p))
