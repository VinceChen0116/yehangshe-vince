"""
rules_registry.py —— baseline 日内规则登记表（用于样本内 / 样本外划分）
======================================================================
每条规则记"决定日"（美东，定规则时已经看过的最后一个交易日）和"生效日"（实盘第一天）。
* 样本内 = 决定日及以前的交易日：规则是看着这些天定的，在这些天上回放必然好看，不能当证据。
* 样本外 = 决定日之后的交易日：只有这里的结果才算检验。
新加 / 修改日内规则时，在这里追加一行（同一次提交）。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    key: str
    name: str
    decided: dt.date      # 定规则时看过的最后一个交易日
    effective: dt.date    # 实盘生效日
    kind: str = "signal"  # signal（影响开不开仓）/ exit / sizing / execution


D = dt.date
RULES = [
    Rule("bl_core", "baseline 核心规则（bl_v8，含 10/20 用户补充：超大正节点目标、路径 1.5 倍、墙外 3 格等）", D(2026, 10, 19), D(2026, 10, 20)),
    Rule("bl_sizing", "按金额开仓 ~$650，≥2 张 +80% 卖一半", D(2026, 10, 20), D(2026, 10, 21), "sizing"),
    Rule("sq_B", "逼空 B：Call 墙 ≥ 0.5 × 现价下方 0.5% 内最大节点", D(2026, 10, 20), D(2026, 10, 21)),
    Rule("sq_C", "逼空 C：现价下方 0.5% 内负节点 ≥ 0.5 × 路径负节点合计 → 不开", D(2026, 10, 20), D(2026, 10, 21)),
    Rule("sq_fuel", "逼空燃料：路径负节点 ≥ 2 × 正节点", D(2026, 10, 20), D(2026, 10, 21)),
    Rule("goog_cooldown", "GOOGL / GOOG 共享冷却", D(2026, 10, 20), D(2026, 10, 21)),
    Rule("pin_1pct", "钉住扩展：路径上或现价 ±1% 内任何负节点 ≥ 3 × 墙 → 不开", D(2026, 10, 21), D(2026, 10, 22)),
    Rule("sq_trend", "逼空走势：15 分钟新高且净涨 ≥ 0.3%", D(2026, 10, 21), D(2026, 10, 22)),
    Rule("spread_8", "买卖价差上限 25% → 8%", D(2026, 10, 26), D(2026, 10, 27), "execution"),
    Rule("stop_25", "期权初始硬止损 −35% → −25%", D(2026, 11, 24), D(2026, 11, 25), "exit"),
    Rule("mark_5s", "B 盯仓：每分钟 REST（靠近触发线 20 秒）→ option-quotes 实时推送每 5 秒（推送断开退回每分钟）", D(2026, 11, 25), D(2026, 11, 27), "execution"),
    Rule("stop_22", "期权初始硬止损 −25% → −22%", D(2026, 11, 27), D(2026, 11, 30), "exit"),
    Rule("dead_17", "18 分钟零动能截断线：当前 ≤ −20% → ≤ −17%（最高 < +4% 不变）", D(2026, 11, 27), D(2026, 11, 30), "exit"),
    Rule("mark_30s", "B 盯仓：实时推送每 5 秒 → 每 30 秒（5 秒噪音太多；推送断开仍退回每分钟）", D(2026, 12, 2), D(2026, 12, 3), "execution"),
    Rule("spread_10", "买卖价差上限 8% → 10%（12/04 AMD、SNOW 等信号被 8% 挡掉，用户定放宽）", D(2026, 12, 4), D(2026, 12, 7), "execution"),
    Rule("pool_50", "B 标的池：按剩余配额 / 剩余交易日压缩（上限 60）→ 每天固定 50 只（配额 < 5,000 时才退回压缩）", D(2026, 12, 4), D(2026, 12, 7), "universe"),
    Rule("rank_premium", "标的池排序：期权成交张数 → 上一交易日 张数 × 权利金 的几何平均（低价股不再靠张数挤占名额）", D(2026, 12, 4), D(2026, 12, 7), "universe"),
    Rule("halfday_noon", "提前收盘日（13:00 收盘）12:00 后不开新仓", D(2026, 11, 25), D(2026, 11, 27)),
    Rule("cutoff_13", "13:00 后不开日内新仓（之前 15:00；依据 backtests/hypotheses/2026-12-21_cutoff_and_reentry.md，"
         "实盘逐笔样本外 10/20–12/11：归一化 −$1,823 → +$937，9 周全部更好）", D(2026, 12, 18), D(2026, 12, 21)),
    Rule("strike_chain", "行权价从期权链全部挂牌行权价里挑（靶心节点最近、虚值 ≤ 0.5% 不变）；之前只在 Heatmap 列出的行权价里挑",
         D(2026, 12, 28), D(2026, 12, 29), "execution"),
]


# 候选规则：只在影子账户跑，不进实盘 B（不算进上面的规则版本分段）。"决定日"之后的交易日才是它的样本外。
CANDIDATES = [
    Rule("shadow_relaxed_lock", "影子组 S：悬崖 / 跳板峰值 < 40% 只保本 +3%，不按棘轮锁利、现货 25% 档不锁涨幅、开盘不锁峰值 85%"
         "（依据 backtests/after_exit/2026-12-02.md，样本内）", D(2026, 12, 2), D(2026, 12, 3), "exit"),
    Rule("shadow_same_snapshot", "影子组 S 对照口径：同一次盯仓里 S 读 B 读过的同一份推送报价（之前 S 后读，可能读到刷新后的价，"
         "12/17 AMZN、12/18 GOOGL / QQQ 因此与 B 出场不同）；B 的取价不变", D(2026, 12, 18), D(2026, 12, 21), "execution"),
    Rule("shadow_no_mig_aligned", "影子组 W：与 B 同规则，墙体迁移同向（看涨 + MIGRATING_UP / 看跌 + MIGRATING_DOWN）不开仓"
         "（依据 backtests/hypotheses/2026-12-21_cooldown_and_score.md，样本内：10/20–12/18 去掉后 +$349 → +$2,347）",
         D(2026, 12, 18), D(2026, 12, 22), "signal"),
]

# 不计入样本外统计的实盘单：程序故障造成、按当时规则本来不会开的单（逐笔由用户决定；原始交易明细保留不改）
_RESTART_1221 = "12/21 12:23 重启丢了当天 Heatmap 历史，当天跌约 2% 的票被当成上涨突破开了逼空（12/22 已修；用户 12/22 定剔除）"
EXCLUDED_TRADES = {f"{acc}20261221-{n}": _RESTART_1221 for acc in ("P", "S") for n in ("0005", "0006")}   # AMD、GOOG


def last_decided(rules=RULES) -> dt.date:
    return max(r.decided for r in rules)


def active_on(day: dt.date, rules=RULES) -> list[Rule]:
    """实盘在 day 这天用的规则（已生效的）。"""
    return [r for r in rules if r.effective <= day]
