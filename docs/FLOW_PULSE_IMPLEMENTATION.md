# Flow Pulse 点火识别：实现说明

- 规则原文：`docs/FLOW_PULSE_IGNITION_RULES.md`（v1.0，用户 2026-12-19 给定，原样保存）
- 实现：`flow_pulse.py`（纯计算，不联网、不下单、不接 B / S）
- 测试：`tests/test_flow_pulse.py`

## 结构

| 规则章节 | 代码 |
|---|---|
| §2.1 方向（buy / sell 判定、Call/Put × buy/sell → ±1） | `classify_side`、`flow_direction` |
| §3 窗口、§6 价格结构、GEX 快照 | `compute_features` → `Features` |
| §4 四道 gate | `gate_scores`、`bid_confirms` |
| §5 领先方向 / gate 确认、§7 点火、§8 观察 / 反转 | `classify` → `Snapshot` |
| §3 WARMING、§10 事件去重 | `FlowPulse.step` |
| §9 阈值 | `SAMPLED`、`FULL_TAPE` |

输入是带时区的 datetime。`compute_features` 自己只取 `time <= t` 的数据，调用方多传了未来数据也不会被读到。

## 规则没写死的地方（12/19 用户逐条定）

| # | 问题 | 定法 | 状态 | 位置 |
|---|---|---|---|---|
| 1 | §4.4 "Call bid bonus +6 / Put bid bonus +7" | **Call 方向 +6**（`bull_bid_safe` 成立时），**Put 方向 +7**（`bear_bid_ask_confirm` 成立时） | 已定 | `BID_BONUS` |
| 2 | "spot 靠近 GEX node" 的距离 | \|spot − node\| ≤ **max(spot × 0.15%, 一档行权价间距)**；间距从 Heatmap 行权价网格读（`strike_step()`），不知道间距时只用 0.15%。SPX 6000：9 点；$100 个股间距 $1：$1 | 已定 | `near_node_limit`、`GexSnap.strike_step` |
| 3 | G1 金额分、成交量加速分用 abs、不分方向 | **只给 60 秒净资金流同向的一边**；逆向一边 G1 整道 0 分（12/21 改，与 dannycyf9 一致；之前两边都拿，对面分数虚高、点火偏少） | 已定 | `gate_scores` |
| 3b | G4 的 bid 加分、负 gamma +5、靠近节点 +5 | 同样只给 60 秒净资金流同向的一边；sweep 分各算各的（12/21 改，与 dannycyf9 一致） | 已定 | `gate_scores` |
| 4 | §7 负 gamma 加速替代价格结构 | Call、Put 都能用（按 §7 公式） | 已定 | `classify` |
| 5 | §8 `fast_rev_lead` 没有定义 | G1 + G2 + G4（总分去掉 G3），对面同理（按用户 12/19 回复的第一种写法；如要"只算 G1"或"G1 + G4"再改） | 已定 | `classify` |
| 6 | spot_move / bounce 的点数口径 | 按 SPX 点数照搬 | 已定 | `classify` |
| 7 | `vol_accel` 张数的行权价范围 | 60 秒与 5 分钟都用 ±0.6%，两个方向都算 | 已定 | `compute_features` |
| 8 | G3 `band_count_10m >= 20` 数什么 | **张数**（12/21 改，与 dannycyf9 一致；之前是笔数） | 已定 | `compute_features`、`gate_scores` |
| 9 | `anchor_spot`（5 分钟涨跌的起点） | **足 5 分钟**：比现价那根 1m bar 早整 5 分钟的 bar 收盘价；反弹看其后 5 根；开盘不足 5 分钟时用窗口内第一根（12/22 用户改；之前取开始 ≥ t − 300s 的第一根，实际只量 3–4 分钟） | 已定 | `compute_features` |
| 10 | `round` 遇到 .5 | 四舍五入 | 已定 | `rnd` |
| 11 | 逆势但反转不成立时能否"点火观察" | 能 | 已定 | `classify` |
| 12 | 窗口边界 | 左开右闭 | 已定 | `window` |
| 13 | WARMING | generations = 已跑的 30 秒时间片数；跨度 = 可识别 flow 的最早到最晚；没有已收完的 1m bar 也算 WARMING | 已定 | `FlowPulse.step` |
| 14 | 尾盘时段 | 收盘前 30 分钟（含起点；12/21 改，原文"15:00 ET 之后"） | 已定 | `Params.close_hhmm`、`tail_minutes` |
| 15 | 阈值套 | Sampled | 已定 | `FlowPulse(thresholds=…)` |
| 16 | 没有 GEX 快照时 | 不是负 gamma、不靠近节点 | 已定 | `compute_features` |
| 17 | §4.4 bid 确认的括号 | 卖盘 > 1.2 × 买盘 **且**（差额 ≥ $120,000 **或** 卖方 sweep ≥ 2 **或** 现价靠近节点）（12/21 改，与 dannycyf9 一致；之前读成"(比例且差额) 或 sweep 或 靠近节点"） | 已定 | `bid_confirms` |
| 18 | §6 bounce | 按方向：Call 用 现价 − 5 分钟最低，Put 用 5 分钟最高 − 现价（`bull_bid_safe`、反转都按领先方向取）（12/21 改，与 dannycyf9 一致） | 已定 | `compute_features`、`classify` |
| 19 | Flow 算哪些到期 | **只算 0DTE**（到期日 = 当天）（12/22 用户定；之前全部到期都算） | 已定 | `flow_pulse_live.flow_from_row` |
| 20 | §10 事件去重 | **滚动 5 分钟**：同状态、同方向，距上一条满 5 分钟才再发（12/22 用户改；规则原文是固定 5 分钟时段，跨界会隔 30 秒连推两条） | 已定 | `FlowPulse.step` |

## 数据上的限制（接实盘前要先定）

1. **（12/19 已改：12/21 起 Flow 采集改成买卖两侧都收，门槛仍是 $50,000；下面是改之前的情况。）我们的 Flow 只有买盘。** 现在的 Flow 采集只订阅单腿、**Ask 侧**、**权利金 ≥ $50,000**（`flow_stream.FILTER`），全天约 1.9 万笔，SPX 约 2,500 笔。这会带来三个后果：
   - 没有 Call sell 和 Put sell。所以方向比例只是 Call 买和 Put 买互相比。
   - G4 的 bid 确认只能靠"靠近节点"一条成立，Call sell sweep、Put sell sweep 永远是 0。
   - $5 万以下的单子全部缺失。

   要按规则完整计算，需要把订阅改成**两侧都要、门槛降低**。Flow 推送本身不花配额，但数据量会大很多。
2. **SPX 1 分钟 K 线**和 **GEX 快照**（net GEX、前三大节点）从哪里取，规则没有规定。Heatmap / GEX 接口每次调用都占配额，30 秒一个时间片的话需要先算清楚配额。
3. 点火事件出来以后怎么用（只记录、推送 Discord、还是进交易），等用户定。

## 实盘接入（12/21 起，只记录）

`flow_pulse_live.py`，由 `main.py --live` 在 Flow 采集启动后自动拉起（`config.flow_pulse_record`，默认开；没有 Moomoo 密钥就只用夜航社的 K 线）。

| 输入 | 来源 | 频率 / 配额 |
|---|---|---|
| 期权 Flow | flow_stream 采集线程回调：单腿、买卖两侧、≥ $50,000，只取 SPX / SPXW 当天到期（0DTE）；同一 aggregate_id 留最后一版 | 实时，0 配额 |
| SPX 1 分钟 K 线 | 每个时间片按优先级取最新、已收完、落后 ≤ 150 秒的一组：① Moomoo `US..SPX` cur-kline（账户 `us_index` 权限为 NONE，盘中可能延时）；② 夜航社 REST（12/21 用户定）：12:30 前每分钟拉一次 `/v1/stocks/bars/SPX?interval=1m`（`bar_at` = 开始时刻），12:30 后每 30 秒拉一次 `/v1/stocks/index-price-now/SPX`，点位并入③的合成器；③ 夜航社推送 `index-price` 经本机中转合成（`spx_index_bars.py`）。都不新鲜 → WARMING。每行记 `bar_src`（moomoo / yhs_bars / yhs_index） | 1 分钟 K 线接口：每次返回当天全部，每 20 根 1 次配额，09:30–12:30 合计约 900 次；index-price-now 每次 1 次，12:30–16:00 约 420 次；推送 0 配额 |
| GEX 快照 | 夜航社 `/v1/derived/heatmap/SPX/snapshot`：最近到期（0DTE）那一档；net GEX = 该档全部行权价之和；前三大节点 = 现价 ±3% 内 \|GEX\| 前 3；行权价间距 = `strike_step()`；时间记为拿到的时刻 | 每 5 分钟 1 次，约 78 次配额 / 天 |

推送：点火 / 反转确认事件（5 分钟去重后）推 Discord 单独的 Webhook（环境变量 `DISCORD_SIGNAL_WEBHOOK_URL`（Spidey Bot 频道），不和 captain-hook 的 B 通知混在一起；没配就不推；`config.flow_pulse_discord`），格式参照 dannycyf9 的【V2 点火】：标题带方向，字段为现价 · 时间、分数、四道 gate、触发依据，页脚"仅供观察，未下单"。

输出（收盘随实盘日志提交）：`live/flow_pulse_<日期>.jsonl.gz`（每 30 秒一行）、`live/flow_pulse_events_<日期>.jsonl`（点火 / 反转确认事件）。

GEX 快照的三处口径（最近到期、net 为全档合计、节点限 ±3%）沿用旧 Flow Pulse，规则原文没写，可再定。

夜航社请求不卡时间片（12/22 限频后改，12/23 起）：备用 K 线（1 分钟 K 线、index-price-now）只在 Moomoo 不可用时才请求，最多等 3 秒；
GEX 快照在后台拉，没回来就先用上一份。正常情况下 Flow Pulse 每天只用约 78 次配额（之前约 1,400 次）。
12/22 下午同账户别的程序占满限频，备用请求卡住主流程，漏了 68 个时间片。

盘中重启（12/22 起）：从 `yhs_data/flow_stream/<日期>.jsonl` 读回最近 15 分钟的 SPX flow、从事件文件读回已推送的事件，窗口不再从 0 积累。
12/21 12:23 重启时没有这一步，12:29 的 CALL 点火是数据没攒满造成的（用完整数据重放没有这一条）。
