# 交接文档：夜航社 (YHS) Dealer GEX 期权系统

> 截至 2026-10-11（周日）晚。写给接手的 Claude session：读完本文即可继续工作，不需要原始对话。
> **用户偏好：所有回复用中文。**

---

## 1. 项目是什么

- 需求来源：用户的规格文档「基于heatmap构造一套可迭代的自动化期权系统-中文版.txt」（原件在用户的 Downloads 里）。要点：
  - 基于夜航社 API（https://docs.yehangshe.com/api ，OpenAPI：`https://api.yehangshe.com/v1/openapi.json`，免费）；
  - **每月 10 万次配额**，只有 HTTP 200 扣 1 次；202/4xx/5xx/health/discover 免费；限频 50 RPM、间隔 ≥1.2s、并发 ≤3；
  - **只用 Python 标准库**（不能 pip 装任何东西）；
  - 4 个阶段：①成交量 Top100 标的池过滤（ETF 白名单 SPY/QQQ/TLT/SOXL/TQQQ、股价 ≥$20、Vol/OI、PCR）；②Heatmap 跳板/悬崖结构识别 + 节点疲劳过滤；③Flow 大单确认（≥$50k Ask 侧、当日量 ≥ OI）；④模拟盘：-35% 止损、+35% 保本、+60% 追踪（回撤 20 个百分点）、+150% 硬顶、16:00 强平，导出 `trades_history.csv`；
  - 模块：`config.py` / `yhs_client.py` / `detector.py` / `paper_trader.py` / `mock_replay.py` / `main.py`。
- 代码最初由另一个 Claude 会话生成（zip：`yhs_gex_system 2.zip`），本 session 负责运行、修 bug、接真实数据、回测和建存档。

## 2. 位置与环境

- 项目目录：`/Users/vince/Documents/yhs_gex_system/yhs_gex_system/`（外层 `Documents/yhs_gex_system/` 还有个解压残留的 `__MACOSX`，可删）。
- **不是 git 仓库**（截至本文写作时）。
- macOS，用户时区 **PDT**（美东 = 太平洋 +3 小时）。
- **机器上只有 Python 3.7**（Anaconda 3.7.4 / 系统 3.7.3），规格要求 3.10+。已做兼容（见 §4），用 `python3` 运行即可。
- **API Key 在 `config.json` 的 `api_key` 字段**（`sk_live_...`，权限 600）。`SystemConfig.load()` 在没传 `--config` 时会自动读取项目目录下的 `config.json`。**绝不能提交到 git / 不能出现在聊天里。** 用户的 Key 曾在聊天中明文出现过，已建议用户考虑在夜航社后台重新生成。

## 3. 已验证的 API 事实（很重要，多数是踩坑得来的）

| 端点 | 结论 |
|---|---|
| `/v1/discover`、`/v1/health` | 免费；`--check` 用它们验证 Key 与配额 |
| `/v1/derived/heatmap/{t}/snapshot` | 返回 `ticker, generated_at, session_date_et, spot_usd, expirations[], cells[{strike_usd, expiration, net_dealer_gex_usd}]`；`expirations` 列出所有可用到期日（SPY/QQQ 每天都有到期日） |
| Heatmap 更新时间（2026-10-13 开盘实测，见 logs/heatmap_open_probe_2026-10-13.log） | **只在常规时段更新，无盘前/盘后数据**。开盘前（实测 09:22–09:34 ET）与收盘后，snapshot 返回 **503 READ_MODEL_UNAVAILABLE**（不计费，客户端会重试约 30 秒），**不是**上一交易日的快照。当天第一个快照（`generated_at` = 09:30:00 ET，即按 5 分钟段开始时间标记）在 **09:34:40–09:35:10 ET 之间**首次可取；之后每 5 分钟一段（每天约 78 段）。所以 09:30 开盘那一刻拿不到当天数据，实盘从 09:35:25 开始拉取是最早可行的时间。开盘后 20 分钟内的旧日期快照不判定休市（`holiday_grace_min`，保留作保险）。收盘后快照不可用时，加速通道扫描改用 history 接口的收盘数据 |
| `/v1/derived/heatmap/{t}/history` | **服务端只保留最近 3 个交易日**。参数 `expiration`(必填)、`from`、`to`、`limit`(24)、`cursor`。**`from`/`to` 只传日期会返回空集，必须传带时区的完整时间**（如 `2026-10-09T09:30:00-04:00`）。每页 24 行，全天 78 个 5 分钟快照≈4 页，最新的在前。**0DTE 全天都有节点，只有收盘前最后一个快照（15:55）cells 为空** |
| `/v1/flow/trades` 等 Flow 端点 | **当前账户 403 `FLOW_ACCESS_RESTRICTED`**。用户说 Flow API 正在"回炉重修"，尚未修好 |
| `/v1/options/contract-intraday/{OCC}` | 合约代码**不能带 `O:` 前缀**（如 `NVDA261016P00220000`）。1 分钟 bar（OHLC、IV、Bid/Ask/Mid 各侧成交量与权利金）。**只有最近一个交易日，且只返回最新 150 根（约收盘前 2.5 小时）**，无分页、`limit` 参数会 400。用户说该数据 15 分钟刷新一次 |
| `/v1/options/contract-greeks-series/{OCC}` | 参数 `from`、`to`(日期)、`interval`(1m/5m/10m/15m/30m/1h)。返回 delta/gamma/vega/theta/charm/`implied_vol_pct`(实为小数，如 0.31)/`underlying_price_usd`，`snapshot_at` 是**不带时区的美东时间**。**`interval=1m` 一次请求返回全天 391 点，配额与 5m 相同**。**历史可回溯 9 个月以上**（2026-01-09 也能拿到）。**09:30 那个点是坏数据**（IV 仅 6%~12%、delta≈0），必须丢弃。用"BS + 该接口的真实 IV + 真实标的价"算出的期权价与真实成交价误差约 1–2 美分（已抽样 19 个时点验证） |
| 503 `READ_MODEL_UNAVAILABLE` "This key recently failed to materialize" | 通常是请求了不存在的合约，重试无意义 |
| 周末请求 | 会带 `notice`：数据可能过期（data_freshness 很大），对回放上一交易日没有影响 |

## 4. 本 session 做过的全部代码改动

1. **Python 3.7 兼容**：`config.py setup_logging` 去掉 `basicConfig(force=True)`，改为手动清理 root handlers。
2. **自动读取 config.json**：`SystemConfig.load()` 未指定路径时读项目目录 `config.json`。
3. **历史回放 Heatmap 时间参数**：`from`/`to` 改为带时区的 09:30–16:00 ET（现在实现在 `archive.py fetch_heatmap_rows`）。
4. **到期日**：曾错误地把周五改成取下周五，**已撤回**。`main.py nearest_friday` = 回放日所在周的周五（周五当天即 0DTE）。
5. **仅 Heatmap 模式**：`config.require_flow_confirm`（默认 True；**用户的 `config.json` 里设为 false**）。False 时跳过阶段3，结构成立即开仓。
6. **Flow 权限错误不再重试**：`detector.py` 收到 401/403 后置 `flow_disabled=True`，本会话不再请求 Flow，并提示切换仅 Heatmap 模式。
7. **历史回放用真实期权价格**（`config.use_real_option_pricing=True`）：`main.py HistoryClient.option_price()` 两层价格源——5 分钟内有 contract-intraday 真实成交 bar 就用成交价；否则用 contract-greeks-series 的真实 IV + 标的价算 BS。`PaperTrader.price_provider` / `delta_provider` 注入；`price_source="real_data"`。开仓时当刻无报价则按 5 分钟内下一个可用报价成交。回放日不是最近交易日时，contract-intraday 发现无数据后不再请求。
8. **行权价不再取整**：`paper_trader.open_position` 在 `strike_mode="target_node"` 时直接用 Heatmap 节点行权价（之前把 COIN 192.5 取整成不存在的 192）。
9. **`yhs_client.py`**：503 且消息含 "recently failed" 时直接报错不重试。
10. **丢弃 09:30 greeks 坏点**；`config.min_option_price=0.05`（期权价低于此值不开仓）。
11. **1 分钟盯市**：`config.greeks_interval="1m"`、`config.intraday_mark_min=1`。历史回放在两个 5 分钟 Heatmap 快照之间逐分钟检查持仓的止损/保本/追踪（0 额外配额）。开仓信号仍按 5 分钟。
12. **开仓过滤**：`config.min_entry_delta=0.15`（真实 |delta| 低于此值不开仓，0=关闭）；`config.no_new_entries_before="09:45"`。**注意：这两个现在是默认开启的，但回测显示效果不明（见 §6），用户尚未决定保留还是关掉。**
13. **每日存档**：新增 `archive.py`（见 §7）；`main.py HistoryClient.load_heatmap` 改为通过 `archive.get_heatmap_rows()` **本地存档优先**，没有才调 API 并顺手存档。
14. `config.py` 新增 `archive_tickers`（17 只）、`archive_max_dte=7`。

> mock 回放（`python3 main.py --replay`）每次改动后都跑过，能正常完成。注意：mock 数据是写死的剧本（如 NVDA 现货 186），**它的盈亏没有参考意义**，只验证流程。

### 已知小问题（未修）
- `main.py` 遇到 API 错误时退出码仍为 0。
- 历史回放的交易 CSV 是追加写入（`append=True`），重跑前要先删/改名旧文件。
- 补存过去日期时，个股"当天周三到期的 0DTE"会漏存（如 NVDA 10-07 当日到期）；每天收盘后正常运行不受影响。
- Flow 恢复后，原四阶段流程还没在真实数据上验证过。

## 5. 常用命令

```bash
cd /Users/vince/Documents/yhs_gex_system/yhs_gex_system
python3 main.py --check                      # 免费：验证 Key 与配额
python3 main.py --replay                     # mock 回放（0 配额，只验证流程）
python3 main.py --replay --source history --date 2026-10-09 \
  --tickers SPY,QQQ,TQQQ,SOXL,NVDA,TSLA,AAPL,AMD,META,MSFT,AMZN,GOOGL,AVGO,PLTR,MSTR,COIN,NFLX \
  --csv trades_history_real.csv              # 真实数据历史回放
python3 archive.py                           # 存档最近收盘日 + 补齐近 3 个交易日缺口
python3 archive.py --dry-run                 # 只看计划
```

## 6. 回测结果演进（17 只标的，仅 Heatmap 模式，每笔 1 张；周四 10-08 用 1DTE，周五 10-09 用 0DTE）

| 版本 | 笔数 | 合计盈亏 | 去掉最大一笔 | 胜率 | 方向正确率 | 盈亏比 | 硬止损平均/最差 |
|---|---|---|---|---|---|---|---|
| 5 分钟盯市（`trades_history_real_5min.csv`） | 55 | +$853 | +$55 | 32.7% | 50.9% | 1.59 | -44.3% / -63.2% |
| 1 分钟盯市（`trades_history_real_1min.csv`） | 55 | +$803 | +$317 | 32.7% | 63.6% | 1.67 | -41.1% / -63.8% |
| 1 分钟 + Delta≥0.15 + 09:45 后开仓（`trades_history_real.csv`） | 49 | +$142 | -$208 | 30.6% | 59.2% | 1.12 | -38.7% / -52.0% |

结论与观察：
- 收益高度依赖少数 +150% 大单；样本只有两天，**噪音大于信号，暂不能下结论**。
- 0DTE 跳空：1 分钟内就能击穿 -35% 止损；周五止损多发生在开仓后 10–20 分钟。
- "买负 GEX 节点行权价"在 0DTE 上常选到深度虚值（delta≈0.001 的彩票合约）。
- 规则之间路径依赖强（每标的每日最多 2 笔、30 分钟冷却、最多同时持仓 5 笔），改一条规则后续开仓全变；09:45 限制只是把"开盘一次性开满 5 仓"推迟到 09:45。
- 早期结论"Delta-Gamma 估算定价"严重失真（如 NVDA 220P 估算 +30.9%，真实 +0.3%）——已全面改用真实期权数据定价。

## 7. 每日存档（已上线）

- `archive.py`：存每只标的**未来 7 天内全部到期日 + 下一个周五**的 Heatmap 全天快照 → `yhs_data/archive/heatmap/{日期}/{标的}/{到期日}.json`；完成标记 `_manifest.json`；当天成交量榜 → `yhs_data/archive/universe/{日期}.json`。幂等；默认补齐最近 3 个交易日缺口；复用 `premarket_workflow.py` 里的 NYSE 交易日历（含节假日）。
- **已存档：2026-10-07（周三）、10-08（周四）、10-09（周五）**，17 只标的全部完成（每个到期日 77–78 个快照），消耗 879 次配额（≈290 次/天，≈6% 月配额/月），3 天 18 MB。
- **期权价格不需要存档**（greeks-series 可回溯 9 个月以上）。
- **定时任务**：Claude 桌面 app 的 scheduled task `yhs-heatmap-daily-archive`（标题"【每日收盘】夜航社 Heatmap 存档"），cron `30 13 * * 1-5`（本地 PDT 13:30 = 美东 16:30），首次运行 2026-10-12 周一。**只在 Claude app 开着时运行**（错过会在下次启动时补跑）；首次可能需要批准工具权限（可在侧边栏点 "Run now" 预批准）。任务文件：`/Users/vince/.claude/scheduled-tasks/yhs-heatmap-daily-archive/SKILL.md`。

## 8. 其他会话加入的文件（不是本 session 写的，未改动）

`premarket_workflow.py`、`premarket_report.py`、`test_premarket.py`、`reports/`、`logs/premarket.log`、`yhs_data/premarket/`、`yhs_data/rank_archive/`：盘前研究工作流（活跃榜 → Heatmap 关键节点 → Flow 确认，输出 long/short/range 观察名单，只出报告不下单），`main.py --premarket` 入口和 README 相应章节也来自那个会话。

## 9. 配额

截至本文：服务端剩余 **97,628 / 100,000**（本月）。

## 10. 下一步（用户尚未选择）

1. 用周三~周五 3 天存档，**一次只改一个变量**做参数对比，并放宽 `max_open_positions` 以减少路径依赖。候选变量：
   - 到期日至少 1DTE/2DTE（避开 0DTE）；
   - `strike_mode: atm`（平值）替代买远端节点；
   - 保本线从 0% 改为锁定 +10%；
   - 是否保留 `min_entry_delta` / `no_new_entries_before`。
2. 等存档积累几周后再做有统计意义的回测。
3. `--live` 实盘模式接真实期权价格：greeks-series 每持仓每分钟 1 次配额（5 仓全天≈2000 次/天，太贵）；更省的方案是持仓期间拉 `/v1/stocks/quote/{ticker}`（未测刷新频率）用 Delta/Gamma/Theta 估算。
4. Flow 修好后：把 `config.json` 的 `require_flow_confirm` 改回 true，验证完整四阶段流程。contract-intraday 的 Ask 侧逐分钟权利金可作为 Flow 的粗略替代，但只覆盖最后 150 分钟。

---

# 附录：云端 session 进展（2026-10-12，分支 `claude/yehangshe-mcp-backtest-8u54ni`）

> 云端仓库：`VinceChen0116/yehangshe-vince`。**本地代码（`yhs_gex_system_2_1.zip`）已与云端改动三方合并，仓库即为唯一最新版本**；本地目录请以仓库为准（`config.json` 不在仓库里，需自行保留）。
> 本地 §4 全部改动（1 分钟盯市、`min_entry_delta`、09:45、`archive.py` 与 10-07~10-09 存档、503 不重试、09:30 坏点等）都在仓库里。

## A. 云端新增（在本地版本之上）
1. Flow 默认关闭：`require_flow_confirm=False`、`pm_require_flow_for_confirm=False`（Flow API 修复中）。
2. **到期日：有 0DTE 用 0DTE，否则 1DTE**（用户 10-12 明确要求；交易日口径，周五→周一算 1DTE，含节假日）；都没有则该标的不交易。`config.expiry_max_trading_dte=1`，在 `detector.parse_heatmap` 实现；历史回放依次尝试回放日、下一个交易日两个到期（经 `archive.get_heatmap_rows`，存档优先；查询结果为空也会存档，下次不再扣配额）。**取代 `nearest_friday`**。注：NVDA 等个股有周一/三/五到期，所以周三也有 0DTE。
3. NYSE 日历从 `premarket_workflow.py` 移到 `config.py`（`premarket_workflow` 仍可导入同名函数，`archive.py` 改为从 `config` 导入），新增 `config.trading_dte()`。
4. **行权价**（合并本地"不取整"与云端"限制虚值"）：目标仍是负 GEX 节点，但在 Heatmap 当前到期的挂牌行权价（`HeatmapSnapshot.strikes`）中，选虚值 ≤ `max_otm_pct`(0.5%) 且离节点最近的一个；挂牌价不取整。没有挂牌列表时才按步长取整并退回上限内。
5. 合并时的取舍：开仓时间用本地 **09:45**；最低价格用本地 `min_option_price=0.05` + `min_entry_delta=0.15`（删去云端的 `min_entry_price_usd=0.20`）。
6. mock 回放的近端到期改为回放当天（0DTE）。
7. 新增 `test_trading_rules.py`（10 个测试，含 192.5 不取整）；`python3 -m unittest test_trading_rules test_premarket` 全部通过；vermin 确认运行时兼容 Python 3.7。
8. 云端容器的 API Key 在本地 `config.json`（gitignore，权限 600）。

## B. 云端回测（合并前的云端代码：5 分钟盯市、无 delta 过滤、09:40、$0.20 门槛、虚值 ≤0.5% 按步长取整）
15 只：SPY,QQQ,TLT,SOXL,TQQQ,NVDA,TSLA,AAPL,AMD,META,MSFT,AMZN,GOOGL,PLTR,AVGO；仅 Heatmap。
| 日期 | 笔数 | 合计 | 胜率 | 方向正确率 | 平均峰值 |
|---|---|---|---|---|---|
| 10-08 | 22 | -$456 | 32% | 64% | +32.8% |
| 10-09 | 25 | -$986 | 20% | 64% | +37.6% |
| 合计 | 47 | -$1,442 | 26% | 64% | +35.4% |

观察：方向对但出场亏（10 笔峰值 ≥+35% 最终全亏，保本线跳空）；硬止损 23 次；午间开仓胜率 13%。文件：`backtests/*_v2.{csv,log}`。与本地 §6（远端节点 +$853，去掉最大一笔 +$55）标的与盯市粒度不同，不可直接比较。合并后的代码结果见 B2。

## B2. 合并后代码的回测（v3，2026-10-12）
17 只（archive_tickers），10-07~10-09；0DTE 否则 1DTE、挂牌行权价虚值 ≤0.5%、1 分钟盯市、δ≥0.15、09:45 后开仓；仅 Heatmap。消耗 183 次配额（Heatmap 走存档）。文件：`backtests/*_v3.{csv,log}`。
| 切片 | 笔数 | 合计 | 去掉最大一笔 | 胜率 | 方向正确率 | 盈亏比 |
|---|---|---|---|---|---|---|
| 全部 | 78 | +$82 | -$742 | 36% | 59% | 1.03 |
| 10-07 周三 | 24 | +$322 | +$124 | 42% | 67% | 1.66 |
| 10-08 周四（个股全为 1DTE） | 25 | +$267 | -$558 | 36% | 52% | 1.17 |
| 10-09 周五 | 29 | -$507 | -$635 | 31% | 59% | 0.46 |
| 0DTE / 1DTE | 57 / 21 | -$300 / +$382 | | 35% / 38% | | 0.81 / 1.26 |
| 早盘 / 午间 / 尾盘开仓 | 51 / 21 / 6 | +$770 / -$442 / -$245 | | 41% / 19% / 50% | | 1.46 / 0.51 / 0.42 |

- 出场：硬止损 42（平均 -38.0%，最差 -49.5%；5 分钟盯市时最差 -63%）、追踪止盈 23（平均 +52.5%）、保本 6、收盘强平 5、硬顶 2。
- 10-07：PLTR/MSTR/COIN/NFLX 无 0DTE/1DTE，按规则跳过；其余 13 只都有周三 0DTE。
- 结论：整体仍是盈亏平衡、靠单笔大赚；**午间开仓持续亏损**（两版回测一致）；硬止损占一半以上。

## C. 下一步候选
- 用合并后的代码 + 10-07~10-09 存档重跑（0DTE 否则 1DTE、虚值 ≤0.5%、1 分钟盯市），作为新基准。
- 0DTE 专用出场规则（分批止盈、放宽硬止损或改为现货跌破正节点止损）、午间不开新仓——一次只改一个变量。

## D. 实盘与云端定时任务（2026-10-12 建立）
- **实盘模式**：`python3 main.py --live --one-day`。A、B 两套独立模拟账户同时运行（`live_universe_mode="both"`）：
  - A（严格异动）= 成交量前 100 → 剔除指数/非白名单 ETF → 量能异动 且 PCR 极端（需求文档原文）；
  - B（宽松）= 成交量前 100 → 剔除指数/非白名单 ETF → 股价 ≥ $20；
  - 两者都**不限方向**（`pcr_direction_filter=False`，用户确认文档没有这条）；共用同一份 Heatmap（A 不额外耗配额）；Discord 标签 `🅰️【A·严格异动】` / `🅱️【B】`；A 交易明细 `*_A.csv`。
  - 实测：Heatmap 无盘前数据，首个快照 09:35 ET 才可用 → 实盘 09:35:25 开始拉取（修复了"开盘即判定休市退出"的 bug）。
  - 09:45 后开仓、15:30 后不开新仓、16:00 强平；同时持仓上限 8。午间：曾设 11:30–14:30 不开新仓，当天改回允许（`no_entry_windows=()`），由回测 big_s05_midday 对比决定。
  - 信号筛选：每轮按信号评分（0–1）从高到低开仓，评分 ≥ 0.5，每账户每天最多 15 笔（`signal_ranking`/`min_signal_score`/`max_trades_per_day`）。
  - 每小时 💓 心跳到 Discord。
- **Discord**：`notify.py`，Webhook 来自 `config.json` 的 `discord_webhook_url` 或环境变量 `DISCORD_WEBHOOK_URL`；`python3 main.py --notify-test` 测试。回测实验（`experiment.py`）跑完也会推送对比表。
- **云端环境变量**（claude.ai/code → 环境 → Environment variables）：`YHS_API_KEY`、`DISCORD_WEBHOOK_URL`。仓库里永远不放密钥。
- **云端定时任务（Routines，每个交易日，新会话）**：
  - `trig_01URbhAaykT4DAwC3zUVE5gk` 09:10 ET：拉最新分支 → `--check` → 后台启动 `--live --one-day` → 守到收盘 → 推送 `logs/live_*.log`、`live/trades_*.csv`。
  - `trig_019k7B2KSVPfARD5HnKhZyH5` 16:25 ET：`archive.py --universe heatmap --expiries near` + `--expiries nearest`（212 只）→ 推送存档 → Discord 🗄️ 通知。约 1,500 次/天。
  - 建议关闭 Mac 上旧的 17 只存档任务（已被云端覆盖）。
- **信号记录**（`signal_log.py`，0 配额）：212 只 × 10/7–10/9，开仓时段内新结构 1,461 个，30 分钟方向收益 +0.023% ± 0.017%（≈0）；午间信号方向并不差（+0.030% ± 0.014%），午间亏损可能来自期权 theta——待大样本回测单独验证。

## E. 大样本控制变量回测（212 只 × 10/7–10/9，2026-10-12）
| 实验 | 相对上一组的改动 | 笔数 | 合计 | 去最大一笔 | 胜率 | 盈亏比 |
|---|---|---|---|---|---|---|
| big_1dte | 对照：0DTE 否则 1DTE，先到先得，午间不开 | 108 | -$361 | -$1,339 | 32% | 0.92 |
| big_nearest | 0DTE 否则最近到期 | 92 | -$1,704 | -$2,682 | 29% | 0.70 |
| big_ranked15 | 评分排序 + 每天 15 笔 | 45 | +$240 | -$287 | 40% | 1.15 |
| big_ranked15_s05 | 评分 ≥ 0.5 | 45 | +$240 | -$287 | 40% | 1.15 |
| big_s05_midday | 午间也开仓（= 当前实盘规则） | 45 | +$232 | -$295 | 38% | 1.14 |

- 评分排序 + 15 笔上限是唯一明显改进；0.5 门槛与午间开仓在 15 笔上限下几乎不起作用（上限在早盘就用完）。
- big_nearest 内按评分三等分：低分组最差（胜率 23%），高分组总额为正但平均 ROI 为负 → 评分仅弱证据。
- 下一步候选：放开每日上限后单独测午间；"负节点在上方的加速形态"（如 IREN 10/16：现价 35.2，负节点 37、正节点 39）作为新候选规则加入信号记录；样本靠每日存档积累。

## F. 止损方式（2026-10-12 起实盘）
- 回测 stop_* 四组（同样 45 笔入场，只改止损）：期权 -35% +$240；标的破节点 0.2% +$856；**标的破节点 0.5% +$1,042（去最大一笔 +$516，胜率 56%，盈亏比 2.08）**；期权 -50% +$796。
- 实盘默认改为 `stop_mode="underlying"`、`underlying_stop_buffer_pct=0.005`、`disaster_stop_pct=-60`：标的反向穿越结构正 GEX 节点 0.5% 才止损，期权 -60% 兜底；保本/追踪/止盈不变。实盘按 5 分钟 Heatmap 现货检查（回测按 1 分钟）。
- 评分权重：去掉/反转「贴近节点」都更差（-$892 / -$651），保留原权重；评分 ≥0.8 两版都亏。

## G. 实盘实时报价（2026-10-13 接入，次日起生效）

夜航社新开放 `/v1/options/quote/{OCC}`（单个）与 `/v1/options/quotes?contracts=a,b,…`（≤50 个），返回最新 bid/ask/mid 与 `quoted_at`，**每个返回的报价 1 配额**；合约代码不能带 `O:` 前缀；只有最新报价、没有历史，所以只用于实盘，回测不变。

- `config.live_quotes=True`：实盘按 **ask 开仓**、按 **bid 盯市与平仓**（不再加 2% 滑点）；**bid 为 0（没有买盘）不开仓**；持仓中 bid 为 0 就按 0 计（不再用中间价估算，用户 2026-10-13 要求）；本轮无报价则沿用上次的真实报价。
- `config.require_live_quote=True`（用户 2026-10-13 要求"不要用估算"）：开仓时拿不到实时报价就**不开仓**，不再退回期权链中间价或公式估算；因此实盘所有持仓都按实时报价盯市，某一轮没报价时沿用上一次的真实报价。
- `main.QuoteBook`：每轮开始用批量接口一次拉齐 A、B 两个账户所有持仓合约；新开仓的合约单独拉一次；同一轮内走缓存。最多 8 笔持仓 × 2 个账户 × 78 轮，一天上限约 1,250 次，通常远低于此。
- 交易 CSV 新增 `price_source`（quote / chain / real_data / bs_fallback）、`entry_bid`、`entry_ask`、`entry_spread_pct`，用于 11 月评估时校准回测的 2% 滑点假设、并决定是否加"价差过大不开仓"的规则（目前只记录，不过滤）。
- 改动前后用 10/12 重放核对：回测结果完全一致（15 笔，+$220.66）。

## H. 2026-10-14 起实盘规则调整：离节点 ≤1%

依据：5 天回测（10/7–10/13，212 只，全部真实期权价格）：

| | 旧规则（距节点 ≤2.5%） | 新规则（距节点 ≤1%） |
|---|---|---|
| 合计 | +$1,262 | +$1,597（5d_dist10） |
| 去最大一笔 | +$735 | +$1,071 |
| 亏损天数 | 2/5 | 1/5（-$12） |

- `config.node_distance_max_pct=0.01`：现价距正 GEX 节点 ≤1% 才算结构成立（旧 2.5%）。其余规则不变（行权价仍按目标负节点、最多虚值 0.5%）。
- **注意（回测 bug 已修）**：早先的"严格平值"组（5d_atm、5d_atm_dist10、4d 之前无此组）把现价四舍五入当行权价，6 笔取到不存在的合约、被 BS 公式估价（`price_source=bs_fallback`），虚增约 +$300。现在 `strike_mode="atm"` 取 Heatmap 挂牌行权价中最近的一个；修正后"平值 + 距节点 ≤1%"（5d_new）只有 +$745，所以**没有**改用平值。
- 每日对比：`daily_compare.py` 在全部存档日上跑旧规则（daily_old）与新规则（daily_new），发 Discord；定时任务"夜航社 新旧规则每日回测对比"美东 17:35（存档完成后）运行，结果在 `backtests/daily_compare/<日期>.json`。

## I. 2026-10-15 起实盘：持仓名额"组合 A"；一个月观察期

依据：5 天回测（10/7–10/13）显示每天 15 笔名额常在中午前用完，下午信号（含尾盘反弹的 Call）开不了仓：

| | 现行（15 笔） | 上限 25 | 12:00 前 ≤10 | **组合 A（25 笔 + 12:00 前 ≤15）** | 组合 C（20 笔 + 12:00 前 ≤10） |
|---|---|---|---|---|---|
| 合计 | +$1,597 | +$2,373 | +$2,254 | **+$2,670** | +$2,416 |
| 盈亏比 | 1.96 | 2.13 | 2.95 | 2.35 | 2.71 |
| 亏损天数 | 1/5 | 1/5 | 0/5 | 1/5 | 0/5 |

- `config.max_trades_per_day=25`、`config.max_trades_before=("12:00", 15)`；同时持仓仍 8 笔；其余规则不变（距节点 ≤1%、目标节点行权价、实时报价、止损止盈）。
- "同方向最多 5 笔"（`max_same_direction`）回测更差，未采用。
- `daily_compare.py` 每天收盘后（定时任务美东 17:35）在全部存档日上跑 7 组：旧规则 / 10/14规则 / 实盘A / A+Flow加分 / 组合C / 午前≤10 / 上限25，发 Discord，结果在 `backtests/daily_compare/<日期>.json`。
- **2026-10-19 起：daily_compare.py 默认只跑隔夜规则回测（6 组）+ 隔夜对账；日内各组暂停，用户要求时用 `--intraday` 临时跑。**
- 用户决定：观察约一个月（约 11 月中）后再做最终决定。

## J. 2026-10-14 起：所有回测一律"真实回测"（硬规则）
用户要求：回测拿到的数据必须尽量和每日模拟交易一致；拿不到的数据用误差最小的估算。现在默认配置 / 参数即真实口径：
* 标的：`experiment.py --universe live`（默认）= 当天实盘 B 账户监控标的（logs/live_<日>.log 或 archive/universe/live_<日>.json），没有实盘日志的日子（10/7–10/9）退回 212 只
* Heatmap：标记 T 的 5 分钟段到 T+5 才用（replay_bar_delay_min=5，与实盘一致）
* 盯市：每 5 分钟一轮（intraday_mark_min=0，与实盘轮询一致）
* 成交价：历史 NBBO（chain-history 30m/1h，±60 分钟内最近一条）的真实买卖价差算单边滑点；当时 bid 为 0 不开仓；查不到报价时单边 2.7%（slippage_pct=0.027 ≈ 实盘实测价差中位 5.3% 的一半）
* daily_compare.py 全部组都按此口径跑；"实盘A" 一组直接与当天实盘逐笔对账（原"实盘复刻"组已并入）

校验（真实回测 vs 实盘）：10/14（10/14 规则）回测 +$2,233 vs 实盘 +$2,251，15 笔对上 12 笔；
10/13（旧规则）回测 −$601 vs 实盘 −$81（当天实盘还是估算价格，实盘数字本身偏乐观），15 笔对上 11 笔。

真实回测 10/7–10/14（6 天）结果：旧规则 −$4,022（90 笔）、10/14 规则 −$4,347（90 笔）、组合 A −$5,339（145 笔）；
只有 10/14 一天赚钱。之前（1 分钟盯市、212 只、提前 5 分钟用 Heatmap）的 +$1.5k~+2.7k 明显高估。

## K. 2026-10-16 起：隔夜期权模拟实盘（overnight_live.py，与日内实盘分开记账）
用户 10/15 定的规则（截图里别人的 MU / LITE / TSM 隔夜单）：
* 标的：212 只存档池 + 最近一个交易日的日内实盘名单
* 15:15 预扫（确定每只能过夜的到期：**10/20 起 = 开仓日之后最近一个有挂牌（拉得到 Heatmap）的到期**，当天到期（0DTE）不看；
  例：周二开仓 → MSFT/SPY 用周三、BRKB 用周五；周三开仓 → SPY 用周四、个股用周五。之前按"每日到期名单"猜，名单随星期几变，
  同一只票会选到不同到期。archive.py near 模式相应存当天 + 次日到下一个周五之间每个交易日的到期）；15:45:15 扫描 1（看 15:40 那根），
  15:50:15 扫描 2（候选再看 15:45 那根，结构相同才算；标记 T 的段约 T+5:10 才出炉）；
  **15:55:15 再确认（10/20 起）**：候选再看标记 15:50 那根（数据约 15:55），现价比 15:45 那根往反方向走超过 0.05%
  （悬崖往上 / 跳板往下）或已越过天花板 / 踏板就不开（confirm_bar_ok，CONFIRM_TOL）；约 15:56 起买入，截止 15:58。
  **影子仓**：没有"同公司冲突 / 15:50 再确认"时本会开、被删掉的单子也按同一时刻 ask 记进同一账本（status=SHADOW_OPEN，
  shadow_reason 写原因），次日一起按 bid 平（SHADOW_CLOSED），Discord 单独列出，不计入隔夜盈亏，用来逐晚检验规则。
  回测同口径：`overnight_controls.py filter --live-expiry --confirm-bar 15:50 --entry 15:56`
  **结构指标（10/21 起只记录、不参与开仓）**：账本每笔（含影子仓）记 node_ratio（天花板 / 踏板 ÷ 最大正节点）、target_pct、
  fuel_neg_pct / fuel_pos_pct（现价往目标 1% 内负 / 正 GEX 占比）、block_ratio（窗口内最大阻挡正节点 ÷ 最大正节点）、
  magnet（±2% 内 |GEX| 最大节点：行权价/正负/本身·前方·背后/比例）、spot_1550。**用户定：积累一周（约到 10/28）再定门槛**。
  候选门槛（待验证）：悬崖天花板 node_ratio ≥ 0.5；燃料 负 ≥ 2 × 正 且负 ≥ 5%；block_ratio ≤ 0.3；跳板踏板是否该小 / 是否避开"磁铁=本身"
* 结构：15:40、15:45 两根快照都成立，局部节点（node_mode="local"）或全局节点任一即可；跳板买 Call、悬崖买 Put
* Flow 确认（必须）：今天 **15:00–15:50**该标的有同方向 Ask 侧（A/AA）单笔 ≥ $5 万 的大单（10/15 用户定：其余时段大单参考价值不大）
* 合约：第一档虚值（接近平值），**每笔约 $1,000**（$750–$1,250 内最接近的张数，单张超 $1,250 不开；10/16 起；单张 $625–$750 凑不进区间时开 1 张，10/19 起），按实时 ask 买，bid 为 0 / 无报价 / 价差 > 中间价 25% 不开；每晚最多 10 笔、**同板块最多 3 笔**（sectors.py，10/16 起），按大单金额排；
  **中概股不做（10/22 起，CHINA_ADRS）**：中概 ADR / 中国 ETF 直接从标的池去掉、不扫描（池里现有 BABA、JD、PDD、TCOM；
  名单另含 BIDU、NIO、LI、XPEV、FUTU、KWEB、FXI 等常见中概，以后进池也自动排除）；回测同样排除。
  **路径检查（10/22 起，path_reason，局部 / 全局模式都查）**：天花板 / 踏板（不含）→ 深渊 / 加速区（含）这段：
  ① 目标节点 |GEX| ≥ 该到期合计 3%；② 路上任何正节点 ≤ 天花板 / 踏板的 50%（挡路的墙）；
  ③ 负 GEX 合计 ≥ 2 × 正 GEX 合计，且负节点个数 > 正节点个数。不通过记影子仓。用户 10/21 定，倍数 2× 是我的建议
  （30 笔实盘里多数路径没有正节点，这几条主要挡 NVDA 那种 +71.5M 墙 / BRKB 加速区 −0.1M 的明显问题；30 笔上效果中性）。
  **财报夜不开**（10/21 起，earnings_reason）：开仓日盘后 / 时间未注明、或次日（及中间休市日）盘前 / 时间未注明发财报的标的
  不开、记影子仓（财报后 IV 骤降，买方多空双杀）。日历 = Nasdaq（api.nasdaq.com，免费，缓存 yhs_data/cache/earnings/），
  拉不到时不拦、日志警告。10/21 当晚 TSLA 385P、IBM 255C（均 10/21 盘后财报）开仓后被用户发现，撤为影子仓；回测同样过滤。
  **同一家公司（GOOG / GOOGL，SAME_COMPANY）方向相反就都不开**（10/20 起；当晚 GOOGL 340C 与 GOOG 332.5P 已从账本撤掉，
  收盘前来不及按实时价补开，当晚 8 笔）。同向时两只都可开（用户未要求合并）；QQQ / SPY 相反方向不受此限
* 次日 09:35 起按实时 bid 卖，每分钟重试，09:45 前全部平掉（无报价按 0 记）；夜里不止损
* 账本 live/overnight_<开仓日>.csv；开 / 平仓都发 Discord
* 定时任务：美东 15:05 `python3 overnight_live.py --open`，09:15 `python3 overnight_live.py --close`
* 回测：overnight_rules_bt.py（同一套规则，P 日 15:55 买、S 日 09:35 卖；--entry 可改买入时刻）。
  10/7–10/14 共 6 晚 58 笔：15:51 买 +$5,012 / 15:55 买 +$4,880 / 15:57 买 +$4,959（胜率 53–57%）；
  价格核对见 validate_overnight_pricing.py（开仓中位误差 3%，平仓 8% 且无系统偏差）
  10/19 "$625–$750 开 1 张"：10/7–10/15 共 7 晚，基准 67 笔 +$20,178 → 68 笔 +$20,578（+$400）；新增 AMD +$709 / MRVL −$323 /
  MRNA −$352，挤掉 HOOD +$399 / V −$763（backtests/overnight_rules_gap_base vs overnight_rules_gap1）
  10/19 笔数上限对比（同 7 晚，未采用，实盘仍 10 笔 / 同板块 3 笔）：10/3 → 68 笔 +$20,578（投入 $66,960）；
  8/3 → 56 笔 +$14,289（$54,600）；5/2 → 35 笔 +$7,355（$34,086，胜率 54%）（backtests/overnight_rules_max8_sec3、max5_sec2）；
  12/3 → 80 笔 +$20,287（$79,159）；15/3 → 95 笔 +$16,494（$93,670）；15/4 → 95 笔 +$15,600（$93,153）。
  排第 11–15 的 27 笔合计 −$4,084，10 笔仍是收益最高、收益/投入最好（30.7%）的上限。
  8 笔 × 每笔 $1,250±$300（总投入 $68,907，与 10 × $1,000 相当）：56 笔 +$18,133，选出的标的与 8 × $1,000 完全相同，
  只是放大；比 10 × $1,000 少 $2,445（backtests/overnight_rules_max8_sec3_b1250），未采用
* 对照分析（overnight_controls.py，10/19）：
  - 财报夜：Nasdaq 财报日历（缓存 yhs_data/cache/earnings/）核对，10/7–10/15 现行规则 68 笔**没有一笔跨财报**，盈亏与财报无关
  - 只看大单（不要结构，方向取 Call/Put 大单金额多的一边，其余规则相同）：只跑了 10/7 一晚（10 笔 −$1,206，现行规则 −$818），
    剩余 6 晚约需 2.2 万配额，**用户定等下月配额再跑**：`python3 overnight_controls.py flow --out backtests/overnight_flow_only
    --nights 2026-10-08,2026-10-09,2026-10-12,2026-10-13,2026-10-14,2026-10-15`
  - 大单过滤（10/19，overnight_controls.py filter，同 7 晚，未采用）：现行 68 笔 +$20,578；
    A 排除指数/杠杆 ETF + 大单只算 7 天内到期 → 44 笔 +$4,369（去最大一笔 −$596，backtests/overnight_rules_noetf_dte7）；
    B 排除 ETF + 大单必须是要买的同一张合约 → 13 笔 −$1,269（backtests/overnight_rules_noetf_contract）。
    现行规则里的大单多是远期/对冲单，但收紧后反而更差：被筛掉的单子才是这 7 晚的主要利润来源；
    只排除 ETF（大单定义不变）→ 66 笔 +$17,559（backtests/overnight_rules_noetf）：被排除的 13 笔 ETF 合计 +$3,206，
    补进来的 11 笔个股合计 +$139；
    大单要求 Vol ≥ OI（新开仓）→ 61 笔 +$9,400（overnight_rules_volOI）；排除 ETF + Vol ≥ OI → 54 笔 +$5,151
    （overnight_rules_noetf_volOI）。隔夜单上，每一种收紧大单定义的做法都比现行差
* **回测到期日 bug（10/19 修）**：overnight_rules_bt 取"存档里第一个有数据的到期"，而每日存档（--expiries near）只存 0DTE/1DTE，
  周五晚上没有实盘用的"下周五到期"→ 回测只剩有周一到期的几只大票（10/16 回测 6 只有结构 / 5 笔，实盘 51 只 / 10 笔）。
  修正：`overnight_controls.py filter --live-expiry` 按实盘 predicted_expiry 选到期、缺的补拉 15:00 后 Heatmap
  （缓存 yhs_data/cache/overnight_heatmap/）；复现 10/16 实盘：候选 24 个一致，10 笔里 8 笔同合约同张数，
  回测平仓价比真实 bid 平均每笔乐观约 $58（≈6%）。archive.py near 模式另存 overnight_friday（下一个周五），
  10/16、10/19 已补存。**以后隔夜回测一律加 --live-expiry**，之前各组（overnight_rules_*）里 10/9、10/16 两个周五夜晚不可信
  （10/9 服务端已无历史 Heatmap，补不回来，仍不完整）。
* 修正版对比（10/7–10/16 共 8 晚，--live-expiry，基准 backtests/overnight_rules_liveexp，对照组 backtests/overnight_lx/<组>）：
  现行 10笔/同板块3 → 78 笔 +$18,365（去最大一笔 +$13,401）；只排除 ETF +$16,325；Vol≥OI +$8,508；排除ETF+Vol≥OI +$5,993；
  排除ETF+7天内 +$4,898；排除ETF+同合约 −$1,629；5/2 +$4,370；8/3 +$12,262；12/3 +$17,367；15/3 +$13,483；15/4 +$12,564；
  8笔×$1,250 +$14,496。排序与修正前一致，现行仍最好；但全部组都靠 10/8、10/13、10/14 三晚，样本外 10/15、10/16 全组亏
* 第二批（10/20，9 晚含 10/19，backtests/overnight_lx/<组>）：现行 base 88 笔 +$19,952；结构容差 0.1% +$18,524、0.2% +$20,979；
  贵的标的开 1 张 +$19,721；排序改相对规模 +$993、结构强弱 +$11,082、随机 3 次 +$4,324 / +$7,521 / +$62。
  → 按大单金额排序明显好于随机（平均 +$3,969）；容差 / 开贵标的差别在噪音内，未采用。
  10/19 回测 +$1,587 vs 实盘 +$1,962，9 笔同合约（回测 +$1,481 vs 实盘 +$768，平仓价仍偏乐观约 $79/笔）
* **实盘复盘（10/20，overnight_review.py → backtests/overnight_live_review/review.json）**：10/15 晚（复算）+ 10/16、10/19 两晚实盘共 30 笔，
  合计 −$7,997，8 胜。看次日 09:35 现价相对节点：**16 笔击穿天花板 / 跌破踏板（反转）−$10,857**，8 笔到达目标 +$4,032。
  - 小节点（< 该到期最大正节点的 50%）7 笔：0 笔到达目标、5 笔反转、−$3,231（用户：小节点当天花板 / 踏板"胡扯"）
  - 目标（深渊 / 加速区）离现价 > 1% 的 15 笔：只 1 笔到达、−$6,798；≤ 0.3% 的 8 笔 5 笔到达、+$656
  - 标记 15:45 → 15:50 那根之间现价已往反方向走的 12 笔：10 笔反转、1 笔到达、−$6,022
  - 一晚押同一方向：10/15 晚 8 Call 全军覆没（SPY 平、半导体 −2~−4%），10/16 晚 8 Put（SPY +0.5% 高开）−$3,965
  - 三条（最大正节点 + 目标 ≤ 1% + 15:50 未反向）同时满足只剩 6 笔 +$132：过滤能止血，但还没证明有正收益。未改规则
* 回测（10/20，9 晚，overnight_lx/<组>）：现行 88 笔 +$19,952；目标 ≤1%（tgt1）67 笔 +$4,660；
  15:50 再确认 + 15:56 买（confirm1550）70 笔 +$9,955；两条都加（tgt1_confirm1550）43 笔 +$5,597。
  拆开看：10/7–10/14（定这两条时没看过的 6 晚）现行 +$25,504 → 两条 +$3,803；10/15–10/19（从这几晚实盘里看出的规则）
  现行 −$5,551 → 两条 +$1,794。两条在"看出它们的那几晚"有效、在其余夜晚大幅变差 → 有事后拟合嫌疑，未采用

## L. 2026-10-15：外部报告（Argon 四日回测）里的出场/过滤思路 —— 真实回测全部更差，未采用
新增三个实验开关（默认关闭，实盘不变）：`ratchet_start_pct/ratchet_keep/ratchet_offset_pct`（连续棘轮，锁定 = 0.8×峰值 − 5.5%）、
`dead_momentum_min/dead_momentum_peak_pct`（开仓满 N 分钟峰值仍 < X% 按当时可卖价离场，只用已发生数据）、`min_entry_rr`（现货→负节点 ÷ 现货→止损位）。
10/7–10/15 共 7 天、真实回测口径（离线缓存跑，基准 166 笔 −$6,062，与 daily_live 的 167 笔 −$6,215 基本一致）：
| 组 | 笔数 | 合计 | 胜率 | 平均ROI | 盈亏比 |
|---|---|---|---|---|---|
| x_base | 166 | −$6,062 | 26.5% | −11.9% | 0.48 |
| x_r10 / x_r15 / x_r20 | 174/170/172 | −$8,541 / −$7,114 / −$7,006 | ~38% | −16.0 / −12.9 / −13.5% | 0.25–0.38 |
| x_dm10_5 / x_dm15_5 / x_dm10_0 | 175 | −$6,415 / −$6,367 / −$6,686 | 14–18% | −12.9 / −16.2 / −13.4% | 0.25–0.34 |
| x_rr10 / x_rr135 / x_rr20 | 146/133/115 | −$7,777 / −$7,379 / −$4,652 | 23–24% | −20.2 / −17.4 / −14.3% | 0.35–0.45 |
| x_mark1（1 分钟盯市） | 173 | −$6,616 | 27.7% | −10.8% | 0.43 |
诊断（x_base）：74/166 笔峰值从未转正（−$9,874，超过总亏损）；峰值 10–60% 区间 42 笔仅 −$688；保本止损实际成交平均 −12.9%、追踪止盈比触发线低约 20 个百分点。
结论：问题在入场（方向正确率 44.6%），不在出场；新想法只作为 daily_compare 影子组观察，不据 7 天改实盘。

## L. 跟大单模拟实盘（tape_live.py，2026-10-19 起）
- 规则见 tape_live.py 文件头：全市场 Ask 侧 ≥$15 万大单（到期 2–75 天、价外 0–8%、量 > OI）→ 5 分钟后看实时 Heatmap（含全部到期）：
  行权价 = 该到期前 4 大负节点、该到期主导墙同向、所有到期合计主导墙「负、在上方」→ 按 ask 买，每笔约 $1,800（至少 1 张，单张超过 $3,600 不开）。
- −22% 止损 / +30% 起追踪 10% / 最多 8 个交易日；每天最多 5 笔新仓、同时最多 10 笔；剩余配额 < 3,000 停止开新仓。
- 账本 live/tape_trades.csv（跨日持仓都在这一个文件），状态 live/tape_state_<日期>.json，实时快照 yhs_data/archive/heatmap_live/。
- 定时任务：每个交易日美东 09:25 启动，16:00 后提交账本。**2026-10-19 用户因配额不足暂停（定时任务已停用，未删除）**；跟单存档照常。
- 回测 tape_follow_bt.py --filter HW（同规则）；依据见 backtests/dennis/reverse_engineering.md。

## M. 日内实盘分钟级盯仓（2026-10-19 用户定，10/20 起生效）
- `position_mark_min = 1`：两次 5 分钟 Heatmap 扫描之间，持仓每分钟拉一次实时期权报价（只拉持仓合约，每个 1 配额），
  按真实 bid 判断硬止盈 +150% / 保本 / 追踪 / 灾难止损（SessionEngine.mark_open）。标的类止损（穿正节点 +0.5%）仍按 5 分钟 Heatmap 现货判断
  （/v1/stocks/quote 实测延迟约 14 分钟，不能用来做分钟级现价）。开仓扫描仍是 5 分钟一轮。
- 日内标的池保持 40 只（用户要求不降）。配额 10/19 已重置为 100,000。2026-10-20 用户定加回 60 只。

## N. 2026-10-20 起：日内实盘改用 baseline（bl_v8 规则）
* `config.intraday_rules = "baseline"`（用户 10/20 决定"现在就切"）。A / B 两个日内账户都走 `BaselineEngine` / `BaselineTrader`；隔夜单（overnight_live.py）不受影响。
* 规则全文：`baseline.BASELINE_NOTES` + `docs/BASELINE_IMPLEMENTATION.md`（含 10/20 用户补充：宁缺毋滥、目标 = 超大正节点、路径 1.5 倍、墙外 3 格、
  墙外侧 50%、磁吸、钉住、至少一格、逼空集中度 / 3 格磁吸、起始点衰减截断、去掉 0DTE 8 分钟截断、零动能截断 18 分钟、25 分钟滞涨）。
* 9 天真实回放（10/7–10/19）：bl_v8 125 笔 −$1,447（胜率 43%，盈亏比 0.67）；旧规则同口径 lg_1min 223 笔 −$6,257。
* Discord 开平仓用 baseline 专用格式（类别 / 评分 / 目标 / 现货止损 / 开仓依据 / 具体平仓原因）。
* 要退回旧规则：把 `intraday_rules` 改回 `"legacy"` 并推送（下一个交易日的 09:10 定时任务生效）。
* 2026-10-20 用户定：baseline 日内每笔按金额开仓，总成本约 $650（$500–$800），单张 > $800 只开 1 张（单张上限 $1,000 不变）；
  ≥2 张时 +80% 卖出一半（文档原规则），其余按棘轮出场。`baseline.contracts_for()`，配置 `bl_target_notional_usd` / `bl_notional_band_usd`。
  次日（10/21）实盘起生效；之前的回放（bl_v8 等）都是每笔 1 张。
* 2026-10-26 晚（美东）用户定：baseline 日内买卖价差上限 25% → **8%**（`config.bl_max_spread_pct=0.08`），10/27 实盘起生效。
  依据：14 天真实回放（10/7–10/26，每笔约 $650）：25% 131 笔 +$985（去最大一笔 +$61，盈亏比 1.10，亏损 8/14 天）；
  **8% 102 笔 +$2,448（去最大一笔 +$1,524，盈亏比 1.39，亏损 5/14 天）**；5% 85 笔 +$1,573（挡掉了价差 5–8% 的赚钱单）。
  三种原型在 8% 下都变好。实盘 10/20–10/26 价差 ≥8% 的 11 笔合计 −$1,830。结果在 `backtests/exp/bl_spr25|bl_spr8|bl_spr5`。
  注意：回放价差取 30 分钟 / 1 小时历史 NBBO，比实盘实时报价粗，门槛精度有限；继续用实盘证据跟踪。
* 2026-10-27：回放 vs 实盘逐笔对账（`backtests/recon/2026-10-20_26.md`）：回放乐观主要来自 ① 坏 / 粗报价让回放跳过实盘会开的亏损单
  ② 事后规则在定规则用过的日子上回放（样本内）③ 0/1DTE 估价误差。已修 ①：`hist_quote` 丢弃 09:30 开盘坏报价（`bl_spr25_q`）。
* **样本内 / 样本外（2026-10-27 起硬规则）**：日内规则登记在 `rules_registry.py`（决定日 / 生效日），新加或修改规则同一次提交登记；
  `python3 oos_report.py --name <实验> [--exclude <没包含的规则>]` 分段统计，**结论只看样本外**。
  首次结果（bl_spr25_q，规则截至 10/21）：样本内 11 天 +$1,790，**样本外 3 天（10/22、10/23、10/26）−$716（盈亏比 0.65）**；实盘同 3 天 −$1,195。
  8% 价差上限（spread_8）目前样本外 0 天。
* 2026-10-27 用户定：先不加新日内规则，积累样本外。定时任务 `trig_012MdVcLm7LFeBh5YeRq7DTx`「夜航社 每日样本外报告（美东 18:20）」
  每个交易日跑 `python3 oos_report.py`（只看实盘，0 配额）→ 推送 `backtests/oos/live.md` → Discord「📐 样本外报告」。
  绑定会话 session_01VcNgmmTwW5SGauso8rdCt3（换定时任务会话时也要一起换）。约 10 个交易日后评估。
* **2026-11-16 用户定：旧规则与 baseline 并行实盘对比。** `config.live_parallel_legacy=True` → 实盘多一个 L 账户（🅻【L·旧规则】）：
  B 的标的池 + 同一份 Heatmap（不额外耗 Heatmap 配额）+ 旧规则（`intraday_rules="legacy"`，SessionEngine/PaperTrader，其余旧规则参数不变）
  + 与 baseline 相同的按金额开仓（`legacy_notional_sizing`，每笔约 $650）。交易明细 `live/trades_<日期>_L.csv`。
  额外配额只来自 L 的持仓实时报价（每分钟每持仓 1 次）和开仓前的 Flow 记录。`oos_report.py` 的"并行对比"段逐日比较 B 与 L；
  live_evidence / 样本外统计仍只算 B。关掉：`live_parallel_legacy=False`。
* **2026-11-25 用户定：L 不再推 Discord，只在后台跑。** `config.live_legacy_discord=False`（默认）→ L 的开平仓、收盘复盘、心跳里的 L 状态都不发；
  `_L.csv` 与日志照常写，B / A 的推送不变。要恢复推送设为 True。

## O. 夜航社 API 计量变更与存档暂停（2026-11-17）
* 夜航社 changelog「Dealer Top-N 深历史与计量」已生效（discover 中 derived.dealer_heatmap_history / dealer_gex_history weight=10；11/17 实测一页扣 10）。
  Heatmap / Dealer GEX 历史每个非空页 10 单位，空页 0；同时服务端保留 Heatmap GEX 2026-08-31 起、Dealer GEX 2026-01-02 起的历史（尽力而为）。
* 每晚收盘存档约 2,500 页 → 约 25,000 单位 / 晚，月配额撑不住。用户 11/17 决定**暂停每晚存档**：定时任务 trig_01DV7G978nPFLwSnTK46TKLf 已停用，
  11/17 跑了一半的存档被停（未提交，在存档会话的本地 git stash）。11/17 起的 Heatmap 不在本地存档，回放需要时按天从服务端拉（10 单位 / 页）。
* 实盘不受影响：实盘用 heatmap snapshot（1 单位）和 options.quote(s)（每份报价 1 单位）。不要换成 heatmap live（10 单位）。
* 新增的期权链 OHLC / 最后成交 / 市场估值只给当前或未来到期的最新值，不能用于历史回放。

## P. 初始止损 −25%（2026-11-24 用户定，11/25 起）
* baseline 出场的期权初始硬止损 −35% → −25%（`baseline.EW.initial_stop_loss_roi_pct`），A / B 账户生效；L（旧规则）不受影响。
* 已登记 `rules_registry.py`：stop_25（决定日 11/24、生效日 11/25），样本外从 11/25 算。没有跑回放（用户未要求）。

## P2. 初始止损 −22%（2026-11-27 用户定，11/30 起）
* −25% → −22%（`baseline.EW.initial_stop_loss_roi_pct`），A / B 账户生效；L 不受影响。登记 stop_22（决定日 11/27、生效日 11/30），样本外从 11/30 算。没有跑回放（用户未要求）。
* 同日用户定：18 分钟零动能截断线 当前 ≤ −20% → ≤ −17%（`stage1_dead_mae_floor_pct`，最高 < +4% 不变），登记 dead_17，11/30 起。−17%～−22% 这段由零动能截断处理，−22% 以下由初始硬止损处理。

## Q. Flow WebSocket 大单采集（2026-11-25 用户定，11/26 起随实盘运行）
* `flow_stream.py`：实盘 `main.py --live` 在后台线程里连夜航社 Flow WebSocket（0 配额；每账户同一入口只能 1 条连接，另一个仓库不用），
  订阅全市场单腿、权利金 ≥ $50,000 的大单（12/19 起买卖两侧都采；之前只要 Ask 侧 A / AA）；只记录，不参与交易。开关 `config.flow_stream_record`（默认开）。
* 原始推送追加到 `yhs_data/flow_stream/<日期>.jsonl`（不提交），收盘后按 aggregate_id 去重写成 `live/flow_stream_<日期>.jsonl.gz`
  （首行 `_meta`：笔数、更新次数、resync 次数、断线区间），随实盘日志一起提交。11/25 盘中实测约 30 笔 / 分钟、推送延迟约 0.2 秒。
* 缺 websockets 库时自动 pip 安装；失败或断线只记日志，不影响交易。4409（同账户已有连接）/ 权限失效时停止重连。

## R. B 盯仓改为实时推送每 5 秒（2026-11-26 用户定，11/27 起；rules_registry: mark_5s）
* `quote_stream.py`：后台线程连 option-quotes 推送（`/v1/stream`，0 配额；与 Flow 采集的 `/v1/flow/stream` 是两个入口，互不占用），
  只订阅 **B** 的持仓合约 + 同行权价另一边（Call/Put 平价反推现价）。每个账户这个入口只能 1 条连接：别的程序（例如自己调试的 BOT）
  同时连 `/v1/stream` 会 4409，本程序就停止推送、B 退回每分钟 REST。
* `main.py` 实盘循环：推送健康时 B 每 `bl_stream_mark_s`=5 秒用推送报价盯一次（扫描 Heatmap 期间也照盯），B 不再走 REST 报价；
  推送断开 / 连不上 → B 自动退回每分钟 REST（+ 靠近触发线 20 秒），日志与 Discord 提示（每天最多 6 次）。A / L 不变（每分钟 REST）。
  开关：`config.bl_stream_quotes`。每轮日志末尾写"B 盯仓：推送 5 秒 / 每分钟 REST"。
* 同时修正：提前收盘日（感恩节次日、平安夜、7/3，13:00 收盘）实盘按 13:00 强平退出，原来会空跑到 16:00。
* 回放同口径：见下一节（分钟线 + 关键分钟 5 秒精查）。

* **2026-12-02 用户定（12/3 起，rules_registry: mark_30s）：5 秒噪音太多，`bl_stream_mark_s` 5 → 30 秒**。推送断开仍退回每分钟 REST；
  回放的关键分钟精查也跟着按 30 秒走（`baseline_replay` 读同一个配置）。12/2 当天实盘进程仍是 5 秒（不重启）。

## S. baseline 回放改用真实瞬时 NBBO + 关键分钟 5 秒精查（2026-11-26 用户定，与 R 同口径）
* `config.replay_tick_quotes=True`（只影响 `baseline_replay.py`）：
  * 开仓：按实盘实际开仓时刻（网格 + `replay_entry_lag_s`=85 秒；11/16–11/25 实盘 46 次开仓中位 84 秒）的真实 NBBO
    （`/v1/options/contract-at-time`，1 配额 / 次）按 ask 成交，bid 为 0 不开、价差上限照实盘——与实盘同一条 `quote_provider` 路径。
    11/16 验证：UBER 回放 ask 1.40 = 实盘 1.40，AVGO 2.28 vs 实盘 2.29。
  * 每分钟盯仓：该分钟整点的真实 NBBO，按 bid 算可卖价（缺的一次并发预取 10 分钟）。
  * 5 秒精查：用 1 分钟成交 K 线（`/v1/options/contract-bars`，每 20 根 1 配额）的高低价 − 半价差 + 1 分钟标的价判断这一分钟
    会不会碰到 / 靠近出场线（`baseline.minute_needs_ticks`：收益率线 ±5 个百分点、现货止损 / 目标 ±0.1%、过保本线后创新高），
    会 → 这一分钟每 5 秒查真实 NBBO；标的价只在靠近现货止损 / 目标时逐点查（`/v1/stocks/at-time`），否则按分钟线性插值。
  * 每个回放日 5 秒精查最多 `replay_tick_budget_day`=3000 配额，超了当天剩下的只按分钟盯（日志写明）。
  * 全部本地缓存在 `yhs_data/cache/{optattime,stkattime,bars1m}/<日期>/`，重跑 0 配额。
* 与实盘的已知差异：实盘 5 秒盯仓的现价用 Call/Put 平价反推，回放用真实标的价；回放只在"可能碰线"的分钟逐点查，
  其余分钟只在整点看一次（K 线是成交价不是 bid，极少数只在报价上碰线的情况可能漏掉）。
* 接口首次请求常返回 202（等约 5 秒免费重试），所以第一次回放很慢（逐点并发 = `max_in_flight`）；盘中跑回放会和实盘抢每分钟 60 次的限频，
  **回测放在收盘后跑**。

## R. 停掉旧规则 L 账户（2026-11-30 用户定）
* `config.live_parallel_legacy = False`：11/30 起实盘只跑 baseline（B，另有 A 严格异动池账户照旧）。L 并行期 11/16–11/27 共 9 个交易日，
  结果留在 `backtests/oos/live.md` 的"并行对比"段（B 48 笔 +$2,658 / L 204 笔 −$5,507）。

## T. B 候选淘汰记录（2026-11-30 用户要求；只记录，不影响开仓，不是规则改动）
* 实盘（12/1 起）：`config.bl_candidate_log=True`。B 每轮每只没持仓的标的，判定结果逐条写 `yhs_data/candidates/<日期>.jsonl`，
  收盘压缩为 `live/candidates_<日期>.jsonl.gz`（随日志一起提交）。outcome：signal / no_signal（reasons = 悬崖 / 跳板 / 逼空各自没通过的原因）/
  blocked（开仓门槛：已有持仓、当日 2 笔、冷却、15:00 后、半日市 12:00 后）/ stale / opened / skipped / exec_rejected。
  frame = Heatmap 快照标记 T，at = 实际判定时刻（T+5 之后）。
* "差一点就开"（几何与触发通过但评分 < 55、日内衰竭拦截）同时在日志里打一行【baseline·候选未过】。
* 统计：`python3 candidate_log.py live/candidates_<日期>.jsonl.gz`（各结构没通过原因的次数、差一点就开的清单、出了信号的去向）。
* 历史日回补：`python3 candidates_replay.py --date D --summary`（0 配额，读 Heatmap 存档；服务端只留 3 个交易日，先
  `python3 archive.py --date D --tickers <当天 B 名单>`）。开仓门槛按当天实盘交易明细复刻。11/16 验证：UBER / AVGO / AMD 三笔开仓时刻一致，
  PFE 11:01 / 11:16 信号实盘同样没开成；只有 PFE 10:51 一根回放有信号、实盘没有（快照差异）。
* 定时任务第 6 步的提交清单没写这个文件（任务提示改不了，classifier 拒绝），每天收盘手动一起提交。

## S. 影子组 S：悬崖 / 跳板放宽锁利（2026-12-02 用户定，12/03 起跑约半个月再看）
* 依据：`backtests/after_exit/2026-12-02.md`（锁利出场的 106 笔里 48% 之后先到 +50% 或目标；悬崖 / 跳板一直拿更好，逼空更差）——样本内，只能用影子组的实盘结果检验。
* 实现：实盘多一个账户 S（`config.live_shadow_relaxed_lock`，默认开），与 B 同一标的池、同一份 Heatmap、同样按金额开仓、同一条报价推送盯仓；
  只把悬崖 / 跳板的出场换成 `baseline.SHADOW_RELAXED_LOCK`（峰值 < 40% 只保本 +3%；现货 25% 档不锁涨幅；开盘不锁峰值 85%），逼空不变。
  不推 Discord，持仓编号前缀 S，交易明细 `live/trades_<日期>_S.csv`。B 的规则、出场、Discord 都不变（B 的 `ew_by_struct` 为空，有测试）。
* S 拿得更久，之后的同票冷却 / 每天 2 笔会和 B 分叉；`oos_report.py` 的"影子组 S vs B"段按（标的、开仓分钟、方向）配对比较，未配对的单列。
* 登记在 `rules_registry.CANDIDATES`（不进实盘规则版本分段）。

## T. 行情推送本机中转：与 yehangshe-vince-2 同机共用 /v1/stream（2026-12-03 用户定）
* 夜航社每账户每个推送入口只能 1 条连接。本仓库实盘（B / S 持仓报价）和 yehangshe-vince-2（SPX 指数 + 0DTE 期权报价，微结构）
  都要用 /v1/stream；Flow 入口（/v1/flow/stream）交给 yehangshe-vince-2（SPXW 逐笔给 Flow Pulse），本仓库共用模式下不采集 Flow。
* `stream_hub.py`：独占上游连接，在 ws://127.0.0.1:8765 提供**同协议**服务；客户端路径 /yhs-live（本仓库，优先级最高）、/gex-micro（对方）。
  上游 200 合约 / 20 标的上限：按优先级分配，排不进的回 limit，被挤掉的回 unsubscribed(hub_capacity)，名额空出自动补订。
  上游断线 → 关闭本机客户端（1012），客户端重连重订；上游 4409 → 60 秒后重试；401–403 / 4003 / 4009 → 停止。
* `quote_stream.py`：环境变量 YHS_STREAM_HUB_URL 存在时连中转（不换 token、绝不直连上游）；中转不可用 → 退回每分钟 REST。
  yehangshe-vince-2 `gexstrat/micro_stream.py` 同样改了（报价连接走中转；共用模式下最多订 160 个合约 = 现价上下各 40 个行权价，给本仓库留 40 个）。
* `run_shared.sh`：同一个定时会话里依次启动中转、本仓库实盘、对方信号程序（$GEX_DIR，默认 /home/user/gex_strategy）。
  对方的 Flow Pulse / 微结构信号发 DISCORD_SIGNAL_WEBHOOK_URL；对方心跳 / 复盘发 DISCORD_WEBHOOK_URL（可用 GEX_DISCORD_WEBHOOK_URL 单独指定）。
* 测试：`tests/test_stream_hub.py`（假上游端到端，含对方真实 MicroStream，0 配额）。12/03 凌晨用真实上游试跑过启动脚本（桩程序）。
