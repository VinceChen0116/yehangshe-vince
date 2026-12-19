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

## 待确认（规则没写死，实现先按下表暂定；改一处即可）

| # | 问题 | 暂定 | 位置 |
|---|---|---|---|
| 1 | §4.4 "Call bid bonus +6 / Put bid bonus +7" 给哪个方向 | Call 卖盘重（`bear_bid_ask_confirm`）是看跌证据，给 **Put** 方向 +6；Put 卖盘重（`bull_bid_safe`）是看涨证据，给 **Call** 方向 +7 | `BID_BONUS` |
| 2 | "spot 靠近 GEX node" 的距离 | \|spot − node\| / spot ≤ **0.15%**（规则里 `g4_node` 0.15 用在 `abs(ratio_60s)` 上，距离没给） | `Params.near_node_pct` |
| 3 | G1 的金额分、成交量加速分用 `abs(fast_net_60s)`、不分方向 | 照原文：两个方向都拿 | `gate_scores` |
| 4 | `vol_accel` 的张数用哪个行权价范围 | 60 秒与 5 分钟都用 ±0.6%（快速资金流范围），两个方向的张数都算 | `compute_features` |
| 5 | G3 的 `band_count_10m >= 20` 数的是笔数还是张数 | 笔数（flow 条数） | `compute_features` |
| 6 | §8 `fast_rev_lead` 没有定义 | 领先方向总分去掉 G3（G1 + G2 + G4）；对面同理 | `classify` |
| 7 | §7 负 gamma 加速（net GEX < 0、加速 ≥ 1.15、同向 sweep ≥ 2）只给 Put，还是两个方向都行 | 按 §7 的公式：两个方向都行（§7 后面的文字只举了 Put） | `classify` |
| 8 | 逆势（`counter_trend`）但反转不成立时，能不能是"点火观察" | 能（规则只说逆势不能点火） | `classify` |
| 9 | `round` 遇到 .5 | 四舍五入（2.5 → 3），不用 Python 的银行家舍入 | `rnd` |
| 10 | `anchor_spot` = "5 分钟窗口起点 bar 的 close" | 窗口内第一根已收完的 bar（开始时刻 ≥ t − 300s）的收盘价，也就是 t − 240s 的价格；另一种读法是 t − 300s 收完那根 | `compute_features` |
| 11 | 窗口边界 | 左开右闭：`t − 60s < time ≤ t` | `window` |
| 12 | §3 WARMING 的 `generations` / `first_time` / `last_time` | `generations` = 已经跑过的 30 秒时间片数；时间跨度 = 能识别方向的 flow 最早到最晚；另外没有 spot（还没有收完的 1m bar）也算 WARMING | `FlowPulse.step` |
| 13 | "15:00 ET 之后" 含不含 15:00 | 含 | `Params.tail_hhmm` |
| 14 | `spot_move` 2.5 / 4 / 6 / 9 / 10、`bounce` 1.5 都是点数；这些数字是哪个标的的口径 | 按点数照搬，看起来是 SPX；用在 SPY / QQQ 上需要另外换算 | `classify` |
| 15 | Sampled / Full tape 用哪套 | Sampled（我们的 Flow 不是完整逐笔） | `FlowPulse(thresholds=…)` |
| 16 | 当时没有 GEX 快照 | `short_gamma` 为假、不算靠近节点 | `compute_features` |

## 数据上的限制（接实盘前要先定）

1. **（12/19 已改：12/21 起 Flow 采集改成买卖两侧都收，门槛仍是 $50,000；下面是改之前的情况。）我们的 Flow 只有买盘。** 现在的 Flow 采集只订阅单腿、**Ask 侧**、**权利金 ≥ $50,000**（`flow_stream.FILTER`），全天约 1.9 万笔，SPX 约 2,500 笔。这会带来三个后果：
   - 没有 Call sell 和 Put sell。所以方向比例只是 Call 买和 Put 买互相比。
   - G4 的 bid 确认只能靠"靠近节点"一条成立，Call sell sweep、Put sell sweep 永远是 0。
   - $5 万以下的单子全部缺失。

   要按规则完整计算，需要把订阅改成**两侧都要、门槛降低**。Flow 推送本身不花配额，但数据量会大很多。
2. **SPX 1 分钟 K 线**和 **GEX 快照**（net GEX、前三大节点）从哪里取，规则没有规定。Heatmap / GEX 接口每次调用都占配额，30 秒一个时间片的话需要先算清楚配额。
3. 点火事件出来以后怎么用（只记录、推送 Discord、还是进交易），等用户定。
