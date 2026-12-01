# 本地修改记录（不是原作者的改动）

## 2026-12-01 · 成交来源改为夜航社每分钟汇总（用户定）

**原因**：原版逐单分页（`/v1/flow/trades`，每页最多 25 条、串行）在 SPXW 0DTE 尾盘追不上成交速度：
11-30、12-01 两天从启动到收盘一直「成交分页追补中」，全程待命，每天约 2,500 units。原版的 Flow 实时推送被夜航社以
4409「同账户已有 Flow 连接」拒绝。用户 12-01 选择改为每分钟汇总。

**改了什么**（都标了 `[本地修改 2026-12-01]`）：
- `config.py`：新增 `nightwatch_flow_source`（环境变量 `NIGHTWATCH_FLOW_SOURCE`，`rest` = 原版，`bucket` = 汇总），默认 `rest`。
- `nightwatch.py`：
  - `Service.flow_buckets`：每 10 秒检查一次；每个整分钟结束约 40 秒后拉 `/v1/flow/tickers/SPX/bucket`（summary + top_contracts，cohort=zero_dte，≤3 页）；
    启动时回补 10 分钟；某分钟 5 分钟后仍没有就跳过计缺失；最新已拉到的分钟结束超过 3 分钟 → 标成交缺口（原规则照常待命）。
  - `NightwatchEngine.apply_flow_bucket`：每个合约每分钟合成最多三笔成交（主动买 / 主动卖 / 未知）。汇总只给 net = ask 侧 − bid 侧，
    按同一分钟同侧（Call/Put）的方向已知占比拆分，**是估算**（原版按每单 NBBO 判断）。
  - `NightwatchEngine.apply_big_print`：每分钟另查一页 ≥$5 万大单，只用于原版的大单异动提示，**不计入成交量**（避免与汇总重复）。
    因此 ≥50 张但 <$5 万的单子不会出异动提示。
  - 汇总模式不连 Flow 推送。
- `tests/test_bucket_flow.py`：新增 5 个测试。原版 97 个测试不变、全部通过。

**口径差异**：成交覆盖是"已核对到最近一个已发布的整分钟"（比现在晚约 1–2 分钟）；`flow_vote_supported`（领先侧至少两笔独立订单）
在汇总模式下按"合约 × 分钟 × 方向"计独立样本，比原版宽松。打分规则、价格形态、pin、GEX、报价均未改。
