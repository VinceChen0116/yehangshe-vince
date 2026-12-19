# Flow Pulse 点火规则

版本：1.0

## 1. 定义

「点火」指 Flow Pulse 状态：

```text
TREND_IGNITION / 顺势点火
```

点火不是单笔大单，也不是单看权利金大小，而是同时满足：

- 四道 gate 的评分；
- 领先方向与对手方向的分数差；
- 至少三个 gate 被确认；
- 价格结构与 gamma 条件。

## 2. 输入

### 2.1 期权 Flow

只使用单腿期权流：

```text
right：C 或 P
side：buy 或 sell
strike：行权价
premium_usd：权利金
contracts：合约张数
has_sweep：是否 sweep
time：事件时间
```

方向转换：

```text
Call buy  = +1
Call sell = -1
Put buy   = -1
Put sell  = +1
```

等价地：

```text
Call 看涨为正
Put  看跌为正
```

`buy` / `sell` 的判定：

```text
buy：
  side 包含 ask
  或 side 为 above_mid / above_bid

sell：
  side 包含 bid
  或 side 为 below_mid / below_ask
```

无法识别方向的 flow 不参与计算。

### 2.2 标的 1m K 线

使用当前标的的 1m K 线：

```text
close
high
low
time
```

### 2.3 GEX 快照

GEX 快照提供：

```text
net_gex
前三大 GEX node 价格
```

使用时间不晚于当前时间片的最新快照。

## 3. 时间窗口

对每一个 30 秒时间片 `t`，只使用 `time <= t` 的数据，不读取未来数据。

窗口定义：

| 用途 | 时间窗口 | 行权价范围 |
|---|---:|---:|
| 快速资金流 | `t-60s ~ t` | 当前 spot ±0.6% |
| 5 分钟 ATM | `t-300s ~ t` | 当前 spot ±0.4% |
| 3 分钟前基准 | `t-480s ~ t-180s` | 当前 spot ±0.4% |
| 10 分钟区间 | `t-600s ~ t` | 当前 spot ±1.0% |
| 3 分钟买卖权利金 | `t-180s ~ t` | 全部行权价 |
| 4 分钟 sweep | `t-240s ~ t` | 全部行权价 |
| 5 分钟价格窗口 | `t-300s ~ t` | 1m K 线 |

至少需要：

```text
generations >= 2
last_time - first_time >= 60s
```

否则状态为：

```text
WARMING
```

## 4. 四道 Gate

每个方向分别计算四道 gate：

```text
G1 快速资金流：满分 30
G2 5 分钟 ATM：满分 25
G3 10 分钟区间：满分 25
G4 结构确认：满分 20
```

### 4.1 G1：60 秒快速资金流

先计算当前方向的比例：

```text
ratio_60s = clamp(fast_net_60s / fast_classified_60s, -1, 1)
aligned   = max(ratio_60s * sign, 0)
```

其中：

```text
sign：Call = +1，Put = -1
fast_net_60s：60 秒内 ±0.6% 行权价范围的净 premium
fast_classified_60s：同一范围、同一窗口内的总 premium
```

方向比例分：

```text
base = round(clamp(aligned / g1_full * 16, 0, 16))
```

金额分：

```text
abs(fast_net_60s) >= 150,000 : +8
abs(fast_net_60s) >= 60,000  : +5
abs(fast_net_60s) >= 20,000  : +3
abs(fast_net_60s) > 0        : +1
```

成交量加速：

```text
vol_accel = contracts_60s / contracts_5m_avg_per_min

vol_accel >= 1.5  : +6
vol_accel >= 1.15 : +4
vol_accel >= 0.9  : +2
```

最终：

```text
G1 = min(30, base + amount_score + accel_score)
```

### 4.2 G2：5 分钟 ATM

只计算当前 spot ±0.4% 的行权价。

```text
ratio_5m = 5 分钟净 premium / 5 分钟总 premium
delta_3m = ratio_5m - ratio_5m_prev_3m
```

`ratio_5m_prev_3m` 来自 `t-480s ~ t-180s` 窗口。

尾部时段：

```text
15:00 ET 之后：static_cap = 5
其他时段：      static_cap = 11
```

计算：

```text
static_part = round(clamp(max(ratio_5m * sign, 0) / g2_full * static_cap, 0, static_cap))
delta_part  = round(clamp(max(delta_3m * sign, 0) / d3m_full * 14, 0, 14))

G2 = min(25, static_part + delta_part)
```

### 4.3 G3：10 分钟区间

只计算当前 spot ±1.0% 的行权价。

```text
band_imb_10m = (看涨张数 - 看跌张数) / 总张数
```

前提：

```text
band_count_10m >= 20
```

否则 G3 = 0。

计算：

```text
aligned_band = max(band_imb_10m * sign, 0)
G3 = round(clamp(aligned_band / g3_full * 25, 0, 25))
```

### 4.4 G4：结构确认

#### Sweep 分

同方向、最近 4 分钟内按合约去重后的 sweep 数量：

```text
>= 3 : +10
= 2  : +7
= 1  : +3
= 0  : +0
```

#### Bid/Ask 确认

Call 方向确认：

```text
call_bid_confirm =
  call_sell_premium_3m > 1.2 * call_buy_premium_3m
  且 call_sell_premium_3m - call_buy_premium_3m >= 120,000

  或 call_sell_sweeps_3m >= 2
  或 spot 靠近 GEX node

bear_bid_ask_confirm =
  call_bid_confirm
  且 (put_buy_premium_3m > 0 或 fast_net_60s < 0)
```

Put 方向确认：

```text
put_bid_confirm =
  put_sell_premium_3m > 1.2 * put_buy_premium_3m
  且 put_sell_premium_3m - put_buy_premium_3m >= 120,000

  或 put_sell_sweeps_3m >= 2
  或 spot 靠近 GEX node

bull_bid_safe =
  put_bid_confirm
  且 call_buy_premium_3m > 0
  且 fast_net_60s > 0
  且 (!short_gamma 或 bounce_pts >= 1.5)
```

Bid 加分：

```text
Call bid bonus：+6
Put bid bonus ：+7
```

#### Gamma 与节点

```text
net GEX < 0：+5
spot 靠近前三大 GEX node：+5
```

节点条件：

```text
abs(ratio_60s) >= g4_node
```

最终：

```text
G4 = min(20, sweep_score + bid_bonus + gamma_bonus + node_bonus)
```

## 5. 方向、领先分数与 Gate 确认

总分：

```text
Call total = Call.G1 + Call.G2 + Call.G3 + Call.G4
Put total  = Put.G1  + Put.G2  + Put.G3  + Put.G4
```

领先方向：

```text
lead_side =
  Call 如果 Call total >= Put total
  否则 Put
```

领先分数：

```text
lead_score = lead_side 的总分
opp_score  = 对面方向的总分
margin     = lead_score - opp_score
```

一个 gate 被确认必须同时满足：

```text
该方向 gate 分数 >= 该 gate 满分的 40%
且该方向 gate 分数 > 对面方向 gate 分数
```

门槛：

```text
G1 >= 12
G2 >= 10
G3 >= 10
G4 >= 8
```

`aligned_gates` 为满足条件的 gate 数量。

## 6. 价格结构

使用 1m K 线：

```text
spot        = 当前时间片之前最后一根 1m bar 的 close
anchor_spot = 最近 5 分钟窗口起点 bar 的 close
spot_move   = spot - anchor_spot

bounce_pts  = max(spot - 5分钟最低, 5分钟最高 - spot, 0)
```

方向判断：

```text
counter_trend =
  Call 且 spot_move <= -4.0
  或 Put 且 spot_move >= +4.0

trend_aligned =
  Call 且 spot_move >= +2.5
  或 Put 且 spot_move <= -2.5

inflecting =
  (ratio_5m - ratio_5m_prev_3m) * sign >= inflect_min

fast_agrees =
  fast_net_60s * sign > 0
  且 G1 >= 12
```

## 7. 点火条件

`TrendIgnition` 必须同时满足：

```text
1. 不是 counter_trend
2. lead_score >= 65
3. lead_score - opp_score >= 20
4. aligned_gates >= 3
5. 不是 overextended_call_chase
6. put_breakdown_ok
7. 满足价格结构或负 gamma 加速条件
```

其中：

```text
overextended_call_chase =
  lead_side 是 Call
  且 (
    spot_move >= 10.0
    或 (spot_move >= 9.0 且 (!short_gamma 或 tail_session))
  )
```

```text
put_breakdown_ok =
  lead_side 不是 Put
  或 short_gamma
  或 spot_move <= -6.0
```

价格结构条件：

```text
trend_aligned
或 (
  short_gamma
  且 vol_accel >= 1.15
  且 lead_sweeps >= 2
)
```

简化为：

```text
Call 点火：
  5 分钟 spot_move >= +2.5
  四 gate 总分 >= 65
  领先对面 >= 20 分
  至少 3 个 gate 通过

Put 点火：
  5 分钟 spot_move <= -2.5
  四 gate 总分 >= 65
  领先对面 >= 20 分
  至少 3 个 gate 通过
```

负 gamma 时，Put 方向可以通过以下条件满足价格结构：

```text
net GEX < 0
且成交量加速 >= 1.15
且同方向 sweep >= 2
```

总评分和至少 3 个 gate 的要求仍然必须满足。

## 8. 其他状态

### TrendWatch / 点火观察

```text
lead_score >= 50
且 lead_score - opp_score >= 14
且 aligned_gates >= 2
```

TrendWatch 仅作为观察状态，不产生点火事件。

### ReversalConfirmed / 反转确认

当满足 `counter_trend` 时进入反转分支。

先决条件：

```text
fast_agrees
inflecting
bounce >= 1.5
fresh_reversal
```

其中：

```text
fresh_reversal =
  G3 对面 > G3 领先
  或 lead G3 <= 8
  或 abs(delta_3m) >= 0.40
```

然后满足以下任一条件：

```text
lead_score >= 60 且 lead_score - opp_score >= 18
或 fast_rev_confirmed
```

`fast_rev_confirmed` 还要求：

```text
对面 G3 > 领先 G3
fast_rev_lead >= 46
fast_rev_lead >= 对面 + 16
lead G1 >= 18
且满足 bid_confirm / sweep / 靠近节点之一
```

## 9. 阈值

### 9.1 Sampled 模式

```text
G1 方向比例：0.45
G2 5 分钟比例：0.25
G2 3 分钟变化：0.25
inflect_min：0.10
G3 区间比例：0.35
G4 节点距离：0.15
```

### 9.2 Full tape 模式

```text
G1 方向比例：0.30
G2 5 分钟比例：0.17
G2 3 分钟变化：0.17
inflect_min：0.07
G3 区间比例：0.22
G4 节点距离：0.10
```

## 10. 事件输出

只有以下状态会产生事件：

```text
TREND_IGNITION
REVERSAL_CONFIRMED
```

事件去重：

```text
时间桶：5 分钟
key：时间桶 + 状态 + 方向
```

同一个 5 分钟时间桶内，相同状态和方向最多产生一条事件。

## 11. 校准说明

1. 阈值需按标的和流类型校准，不能假定一个品种的阈值直接适用于所有品种。
2. Sampled 流的 sweep 覆盖率低于完整逐笔流，sweep 条件会比 full tape 更稀疏。
3. GEX 节点、net GEX 和 spot 都使用当前时间片之前最近的可用数据。
4. 点火是状态识别，不是订单指令；实际交易还需要独立的风险、报价和仓位校验。
