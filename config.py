"""
config.py —— 系统配置数据类 (SystemConfig) 与美东时间工具
=========================================================
仅依赖 Python 3.10+ 标准库。

API Key 读取优先级：
  1. 命令行 --config 指定的 JSON 文件中的 "api_key"
  2. 环境变量 YHS_API_KEY
  （请勿把 Key 硬编码进源码或提交到 Git）

真实 API 对照（https://api.yehangshe.com/v1/openapi.json）：
  阶段1 成交量榜单   GET /v1/market/options-volume-rank      （固定 Top150，不接受 limit，无股价字段）
  阶段2 Heatmap      GET /v1/derived/heatmap/{ticker}/snapshot
  阶段3 Flow 大单    GET /v1/flow/trades?tickers=&min_premium_usd=
  阶段4 期权链       GET /v1/options/chain-snapshot/{ticker}?expiration=
  免费元数据         GET /v1/discover , /v1/health
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
from dataclasses import dataclass, field, fields

log = logging.getLogger("yhs.config")

# ---------------------------------------------------------------------------
# 宽基指数黑名单（无论如何剔除）
# ---------------------------------------------------------------------------
INDEX_BLACKLIST = frozenset({
    "SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW", "VIX", "VIXW", "XSP", "DJX",
    "OEX", "XEO", "MRUT", "XND", "VXN", "RVX", "SKEW",
})

# 同一底层的不同代码（2026-10-20 用户定）：GOOGL/GOOG 都是 Alphabet，共享平仓冷却期
SAME_UNDERLYING_GROUPS = (
    frozenset({"GOOGL", "GOOG"}),
)


def same_underlying(ticker: str) -> frozenset:
    """返回与 ticker 同一底层的全部代码（含自身）；不在任何分组里就只有它自己。"""
    for g in SAME_UNDERLYING_GROUPS:
        if ticker in g:
            return g
    return frozenset({ticker})

# 常见 ETF / ETN 名录（用于识别"非白名单 ETF"并剔除）。
# 榜单接口不返回证券类型，故采用本地名录；若接口行内带有 asset_type/is_etf 字段会优先使用。
KNOWN_ETFS = frozenset({
    # 宽基/风格
    "SPY", "QQQ", "IWM", "DIA", "VOO", "IVV", "VTI", "RSP", "MDY", "IJR", "IJH", "QQQM", "SPLG",
    "VUG", "VTV", "SCHD", "MTUM", "QUAL", "USMV",
    # 杠杆/反向
    "TQQQ", "SQQQ", "SPXL", "SPXS", "SPXU", "UPRO", "SSO", "SDS", "QLD", "QID", "TNA", "TZA",
    "SOXL", "SOXS", "LABU", "LABD", "FAS", "FAZ", "TECL", "TECS", "UVXY", "SVXY", "VXX", "VIXY",
    "NVDL", "NVDX", "NVD", "TSLL", "TSLQ", "TSLZ", "CONL", "MSTU", "MSTX", "MSTZ", "BITX", "AMDL",
    "YINN", "YANG", "BOIL", "KOLD", "UCO", "SCO", "NUGT", "DUST", "JNUG", "JDST", "TMF", "TMV",
    "TBT", "UDOW", "SDOW", "FNGU", "FNGD", "BULZ", "GUSH", "DRIP", "ERX", "ERY", "SH", "PSQ",
    "SMCX", "PLTU", "GGLL", "AAPU", "METU", "AMZU", "MSFU",
    # 行业 / 主题
    "XLF", "XLE", "XLK", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC", "XBI", "XOP",
    "BLOK", "BOTZ", "FIW", "ITA", "KORU", "MAGS", "MJ", "MOAT", "URNM", "SPCX", "DRAM",
    "XME", "XRT", "XHB", "KRE", "KBE", "SMH", "SOXX", "IBB", "ITB", "IYR", "VNQ", "OIH", "GDX",
    "GDXJ", "SIL", "SILJ", "COPX", "URA", "LIT", "TAN", "ICLN", "JETS", "ARKK", "ARKG", "ARKW",
    "ARKF", "ARKQ", "IGV", "CIBR", "HACK", "KWEB", "FXI", "MCHI", "EWZ", "EWJ", "EWW", "EWT",
    "EWY", "EWG", "EWU", "INDA", "EEM", "EFA", "VWO", "IEMG", "VEA", "ASHR",
    # 债券 / 商品 / 加密 / 汇率
    "TLT", "IEF", "SHY", "HYG", "LQD", "JNK", "AGG", "BND", "TIP", "EMB", "BIL", "SGOV", "SHV",
    "GLD", "IAU", "SLV", "USO", "UNG", "DBA", "DBC", "PDBC", "CPER", "WEAT", "CORN",
    "IBIT", "FBTC", "GBTC", "BITO", "ETHA", "ETHE", "ARKB", "BITB", "UUP", "FXE", "FXY",
})


@dataclass
class SystemConfig:
    # ------------------------------------------------------------------ API
    api_key: str = ""
    base_url: str = "https://api.yehangshe.com"
    request_timeout_s: float = 20.0

    # ------------------------------------------------------------------ 配额与限流
    monthly_quota: int = 100_000          # 每月配额上限
    quota_reserve: int = 1_500            # X-Quota-Remaining 低于此值触发熔断，停止一切计费请求
    quota_soft_floor: int = 5_000         # 低于此值进入"节流模式"：标的池自动压缩
    safe_rpm: int = 50                    # 平台 60 RPM，安全上限 50
    min_request_interval_s: float = 1.2   # 串行请求最小间隔
    max_in_flight: int = 3                # 平台并发 5，系统上限 3
    rate_remaining_floor: int = 3         # X-RateLimit-Remaining ≤ 此值时等待窗口重置
    rate_wait_cap_s: float = 61.0         # 剩余次数过低时最多等多久；实盘设 5 秒（main.run_live）：同账户别的程序占满时不必整分钟干等
    max_202_retries: int = 8              # 202 免费重试轮数（指数退避）
    max_503_retries: int = 3
    max_network_retries: int = 3
    backoff_base_s: float = 2.0
    backoff_cap_s: float = 60.0

    # ------------------------------------------------------------------ 阶段1 标的池
    universe_top_n: int = 100
    universe_fetch_time: str = "09:25"    # 每日拉取榜单的美东时刻（盘前；若当日榜单盘前为空可改为 "09:35"）
    etf_whitelist: tuple = ("SPY", "QQQ", "TLT", "SOXL", "TQQQ")
    min_spot_usd: float = 20.0            # 股价门槛（榜单无股价，在首次 Heatmap 拉取时用 spot_usd 惰性过滤，零额外配额）
    vol_oi_min: float = 0.65
    oi_growth_min: float = 0.05           # 小数比例，0.05 = 5%
    pcr_bull_max: float = 0.60
    pcr_bear_min: float = 1.60
    require_volume_anomaly: bool = True   # 必须满足 Vol/OI 或 OI 增幅
    require_pcr_extreme: bool = True      # 必须满足 PCR 极端倾斜
    # 结构方向与 PCR 偏向相反时放弃信号。需求文档没有这条，是初版代码的额外解读；2026-10-12 用户确认不限方向，默认关闭
    pcr_direction_filter: bool = False
    # 实盘标的池：both = A、B 两套独立账户同时运行（推荐）；strict = 只跑 A；broad = 只跑 B
    #   A（严格异动）：成交量前 100 → 剔除指数/非白名单 ETF → 量能异动 且 PCR 极端（需求文档阶段 1 原文）
    #   B（宽松）：成交量前 100 → 剔除指数/非白名单 ETF → 股价 ≥ min_spot_usd，不要求异动与 PCR
    live_universe_mode: str = "both"
    # 2026-11-16 用户定：旧规则（legacy）与 baseline 并行实盘对比。L 账户 = B 的标的池 + 同一份 Heatmap（不额外耗 Heatmap 配额）
    #   + 旧规则 + 与 baseline 相同的按金额开仓（每笔约 $650）；交易明细 *_L.csv，Discord 标签 🅻
    live_parallel_legacy: bool = False   # 11/16–11/27 并行跑旧规则 L 账户；用户 11/30 定停掉，只跑 baseline
    live_legacy_discord: bool = False  # 2026-11-25 用户定：L（旧规则）不再推 Discord（开平仓、收盘复盘、心跳里的 L 状态），只在后台跑、照常写 *_L.csv 与日志
    flow_stream_record: bool = True   # 实盘同时用 WebSocket 采集全市场 ≥$50k 单腿大单（flow_stream.py；只记录、0 配额；11/25 用户定；12/19 起买卖两侧都采）
    flow_pulse_record: bool = True    # 新版 Flow Pulse 点火识别（flow_pulse_live.py；SPX、只记录；K 线 Moomoo、GEX 每 5 分钟 1 次配额；12/21 用户定）
    flow_pulse_discord: bool = True   # 新版 Flow Pulse 点火 / 反转确认推 Discord（环境变量 DISCORD_SIGNAL_WEBHOOK_URL，Spidey Bot 频道；没配不推；12/21 用户定）
    live_persist_state: bool = True         # 12/03 用户要求：实盘随时存盘（live/state_<日期>[_账户].pkl），进程重启后自动接续持仓、编号与当日交易
    live_shadow_relaxed_lock: bool = True   # 影子组 S（12/02 用户定，12/03 起跑约半个月）：与 B 同信号同标的池，只把悬崖 / 跳板的锁利放宽；不推 Discord，不影响 B
    live_shadow_no_mig_aligned: bool = True  # 影子组 W（12/21 用户定，12/22 起跑）：与 B 完全同规则，只多一条——墙体迁移同向（看涨 + MIGRATING_UP / 看跌 + MIGRATING_DOWN）不开仓；不推 Discord，不影响 B
    bl_skip_migration_aligned: bool = False  # 墙体迁移同向的信号不开仓（只给影子组 W 打开；B / S 不设）
    position_id_prefix: str = "P"            # 持仓编号前缀（影子组 S 用 "S"，日志里好区分）
    bl_exit_overrides_by_structure: dict | None = None   # {结构名: ExitWeights 覆盖}；只给影子组 S 用（B 不设）
    legacy_notional_sizing: bool = False  # 旧规则也按 bl_target_notional_usd 开仓（只在 L 账户打开；旧规则原来每笔 contracts_per_trade 张）
    universe_rank_by: str = "premium_contracts"  # 2026-12-04 用户定（12/07 起）：按上一交易日 张数 × 权利金 排名（旧 = contracts 只看张数）
    live_fixed_universe_size: int = 50    # 2026-12-04 用户定（12/07 起）：B 每天固定盯 50 只（先说 65，同日改 50），不按预算守卫压缩；剩余配额 < quota_soft_floor 时才退回预算守卫。0 = 旧行为
    max_universe_size: int = 60           # 预算守卫上限（10/19 60 → 40；2026-10-20 用户定加回 60）
    est_polls_per_ticker_day: int = 78    # baseline 全天 5 分钟一根：09:35–16:00 ≈ 78 次/标的/日（旧规则午间 12 分钟时约 57）
    flow_chain_budget_share: float = 0.15 # 每日预算中预留给 Flow/期权链的比例
    poll_offset_s: int = 25               # Heatmap 为 5 分钟固定采样，整点后延迟 25s 拉取以确保该段已归档
    holiday_grace_min: int = 20           # 开盘后这么多分钟内拿到旧日期快照只视为尚未更新；之后仍是旧日期才判定休市

    # ------------------------------------------------------------------ 阶段2 Heatmap 轮询
    session_open: str = "09:30"
    session_close: str = "16:00"
    fast_windows: tuple = (("09:30", "11:30"), ("14:30", "16:00"))
    fast_poll_min: int = 5
    slow_poll_min: int = 12               # 11:30-14:30 午间降频（只用于旧规则；baseline 全天 5 分钟）
    poll_open_positions_fast: bool = True # 持仓标的始终按 5 分钟盯市（风控优先）
    # 日内规则：baseline = docs/AGENT_REPRODUCTION_BLUEPRINT_HEATMAP_AND_TPSL.md（baseline.py，2026-10-20 用户定，实盘默认）；
    #   legacy = 旧规则（最大正/负节点 + 距离 ≤1% + 0–1 评分 + 标的破节点止损），只留作回测对照
    bl_enable_avalanche: bool = False          # baseline：先不做雪崩结构（2026-10-20 用户定）
    bl_fast_mark_s: int = 20                   # baseline 实盘：持仓靠近触发线时每 20 秒盯一次（平时 position_mark_min 分钟）
    # 2026-11-26 用户定（11/27 起，rules_registry: mark_5s）：B 账户持仓改用 option-quotes 实时推送报价（0 配额）每 bl_stream_mark_s 秒盯一次；
    #   推送断开 / 连不上时自动退回每分钟 REST（+ 靠近触发线 20 秒）。A / L 不变。回放同口径见 HistoryClient（分钟线 + 关键分钟 5 秒精查）。
    bl_stream_quotes: bool = True
    # 2026-12-02 用户定（12/3 起，rules_registry: mark_30s）：5 秒噪音太多 → 每 30 秒盯一次
    bl_stream_mark_s: int = 30
    # 2026-11-30 用户要求：B 候选判定 / 淘汰原因逐条落盘（candidate_log.py；只记录、0 配额、不影响开仓）
    bl_candidate_log: bool = True
    bl_max_spread_pct: float = 0.10            # baseline 执行层保护：买卖价差 > 中间价 10% 不开（2026-12-04 用户定 8% → 10%，12/07 起；10/27–12/04 为 8%，更早 25%）
    bl_exit_overrides: dict | None = None      # baseline 出场参数覆盖（ExitWeights 字段名 → 值），只给回放做对比；None = 按 baseline.EW
    bl_max_contract_cost_usd: float = 1000.0   # baseline 日内：单张成本（ask × 100）超过 $1,000 不开（2026-10-20 用户定）
    bl_target_notional_usd: float = 650.0      # baseline 日内：每笔总成本目标约 $650（2026-10-20 用户定：贵的少开、便宜的多开，盈亏可比）
    bl_notional_band_usd: float = 150.0        # 允许 ±$150（$500–$800）；单张就超过 $800 时只开 1 张
    intraday_rules: str = "baseline"   # 2026-10-20 用户定：日内实盘切 baseline（bl_v8 规则）；"legacy" = 旧规则（只做回测对照）
    position_mark_min: int = 1            # 实盘：两次 5 分钟扫描之间，每 N 分钟用实时期权报价盯一次持仓（0 = 关闭；2026-10-19 用户定 1）
    # 实盘用 /v1/options/quote(s) 的实时 bid/ask：按 ask 开仓、按 bid 盯市与平仓（每轮 1 次批量请求，
    # 每个返回的报价 1 配额）。仅实盘生效；历史回放没有历史报价，仍用分钟成交价 + 滑点
    live_quotes: bool = True
    require_live_quote: bool = True       # 实盘拿不到实时报价就不开仓（不用期权链中间价或公式估算）
    # 到期选择：有 0DTE 用 0DTE，否则用最近的到期日（交易日口径，2026-10-12 用户规则）。
    #   设为整数 N 则只接受 ≤N 个交易日的到期（如 1 = "0DTE 否则 1DTE"，都没有则该标的不交易）
    expiry_max_trading_dte: int | None = None
    expiry_search_trading_days: int = 10  # 历史回放/存档向后探测最近到期日的最大交易日数（覆盖月度到期 + 节假日）
    node_distance_max_pct: float = 0.01   # 现货距正 GEX 节点 ≤ 1%（2026-10-14 起实盘；旧规则 2.5%，5 天回测见 5d_dist10）
    # 节点定义：king = 全到期日最大正 / 最大负 GEX（现行）；
    # local = 局部节点（2026-10-15 加入回测对比）：现货 ±node_distance_max_pct 内最大的正 GEX 作地板/天花板，
    #   再取它与下一个显著正节点之间最强的负 GEX 作加速区/深渊；显著 = 占该到期 |GEX| 合计 ≥ local_min_share
    node_mode: str = "king"
    # JUNK 体系第一批过滤（2026-10-18 加入回测对比，默认全关 = 实盘不变）：
    junk_reinforce: bool = False        # 节点加固：正节点（地板/天花板）GEX 现在 ≥ 2 根前（"那个底越来越长"）
    junk_body_confirm: bool = False     # 实体确认：上一根 5 分钟收盘也在节点正确一侧（只看实体，不看影线）
    junk_between_pillars: bool = False  # 卡在两大柱子之间不做：现价处在上下两个最大 |GEX| 节点之间的 30%–70%
    junk_midday_garbage: bool = False   # 午后垃圾时间：12:00 前已上下两头都扫过开盘 30 分钟区间 → 12:00 后不开新仓
    # 评分"新鲜度"一项的算法：touches = 数节点被测试次数（旧）；dynamics = 看正节点 GEX 最近 2 根的变化
    #   （Nightwatch：节点在变大才可靠、缩水是被打空；JUNK：底越来越长 = MM 加固）。+20% 及以上满分，持平 0.5，−20% 及以下 0 分
    score_fresh_mode: str = "touches"
    local_min_share: float = 0.03
    fatigue_touch_band_pct: float = 0.004 # 距节点 ≤ 0.4% 视为一次"测试回踩"
    fatigue_reset_band_pct: float = 0.008 # 离开 ≥ 0.8% 后再回来才计新的一次
    fatigue_max_tests: int = 3            # 测试次数 > 3 视为节点疲劳
    max_snapshot_age_min: float = 15.0    # Heatmap 内容时间过旧则跳过本轮

    # ------------------------------------------------------------------ 阶段3 Flow 确认
    require_flow_confirm: bool = False    # Flow API 修复中，暂时默认关闭。False = 仅 Heatmap 模式：跳过阶段3，结构成立即开仓
    flow_min_premium_usd: float = 50_000.0
    flow_window_min: int = 15
    flow_recheck_min: int = 10            # Flow 未确认后，同一标的 10 分钟内不再重查（< 15 分钟窗口，不会漏单）
    flow_page_limit: int = 25             # /v1/flow/trades 的 limit 上限是 25
    # Flow 的用法（实验）："gate" = 规格原文（结构成立后近 15 分钟内要有大单，没有就等后面的大单）；
    #   "lookback" = 结构出现时往回看 flow_lookback_min 分钟要有大单，没有就放弃这个结构（不再等）；
    #   "bonus" = 不拦信号（需 require_flow_confirm=false），有大单的信号排序时加 flow_bonus 分
    flow_mode: str = "gate"
    flow_record: bool = True              # 只记录不决策：每笔开仓前查一次 Flow，结果写进交易明细与 Discord（每笔 1–2 次配额）
    flow_lookback_min: int = 30
    flow_bonus: float = 0.2
    flow_max_dte: int = 0                 # >0：只认到期天数 ≤ 此值的大单（0 = 不限）
    flow_max_moneyness_pct: float = 0.0   # >0：只认 |价内外程度| ≤ 此值的大单（接口字段 min_moneyness_pct，0.02 = 2%）
    flow_require_vol_ge_oi: bool = True
    flow_contract_lookup_fallback: bool = True   # 行内缺少 volume/OI 时调用 contracts/lookup 补查（每笔 1 次配额）
    flow_max_lookups_per_signal: int = 2

    # ------------------------------------------------------------------ 阶段4 模拟交易
    strike_mode: str = "target_node"      # "target_node"：买负 GEX 节点行权价（受 max_otm_pct 限制）；"atm"：买最近平值；"itm"：买价内约 itm_depth_pct 的挂牌行权价
    itm_depth_pct: float = 0.01           # strike_mode="itm"（实验）：买价内约 1% 的挂牌行权价
    max_otm_pct: float = 0.005            # 行权价最多虚值 0.5%：负节点更远时，改买 Heatmap 挂牌行权价中虚值 ≤0.5% 且离节点最近的
    strike_from_chain: bool = True        # 12/28 用户定（12/29 起）：target_node 从期权链全部挂牌行权价里挑（之前只在 Heatmap 列出的行权价里挑）；期权链拿不到时仍用 Heatmap 的
    use_chain_greeks: bool = True         # 期权链若返回 delta/gamma 则使用，否则用默认值
    default_delta: float = 0.45
    default_gamma: float = 0.04
    fallback_iv: float = 0.45             # 期权链不可用时，用 BS 由现货换算权利金
    risk_free_rate: float = 0.04
    # 单边滑点（仅在拿不到真实报价时兜底）：2.7% ≈ 实盘实测买卖价差中位 5.3% 的一半（2026-10-14 校准）。
    # 实盘只用实时报价不估算；回放优先用历史 NBBO 的真实价差
    slippage_pct: float = 0.027
    # 历史回放：用真实期权数据开仓与盯市（每个合约 2 次配额）——
    #   contract-intraday 真实成交价（仅最近 150 分钟）优先，其余时段用 contract-greeks-series 的真实 IV + BS
    use_real_option_pricing: bool = True
    greeks_interval: str = "1m"           # contract-greeks-series 粒度：1m 一次请求即全天 391 点，配额与 5m 相同
    # 回放时 Heatmap 快照的可用延迟：标记为 T 的 5 分钟段要到 T+5 才拿得到（2026-10-13 实测）。
    # 5 = 与实盘一致（2026-10-14 起默认）；0 = 旧回测口径（在 T 时刻就用 T 段数据，比实盘早 5 分钟）
    replay_bar_delay_min: int = 5
    # 回放用 /v1/options/chain-history 的真实历史 NBBO（30 分钟 / 1 小时粒度）：按开仓时的真实买卖价差算单边滑点，
    # 当时 bid 为 0 不开仓；查不到报价时退回 slippage_pct
    replay_hist_spread: bool = True
    # 历史回放持仓盯市间隔（分钟）；0 = 只在 5 分钟 Heatmap 快照时盯市 = 与实盘每 5 分钟一轮一致（2026-10-14 起默认）
    intraday_mark_min: int = 0
    # 2026-11-26 用户定（与实盘 mark_5s 同口径）：baseline 回放的开仓 / 盯仓价改用当时的真实 NBBO（/v1/options/contract-at-time，1 配额 / 次），
    #   每分钟一次；用 1 分钟成交 K 线（contract-bars，每 20 根 1 配额）+ 1 分钟标的价判断这一分钟里会不会碰到出场线，
    #   会碰到的分钟再按 bl_stream_mark_s（5 秒）逐点查真实 NBBO 与标的价（stocks/at-time）。数据全部本地缓存，重跑 0 配额。
    replay_tick_quotes: bool = True
    # 实盘开仓不在 5 分钟网格整点：要先等 poll_offset、再逐只拉完 Heatmap 才排序开仓。11/16–11/25 实盘 46 次开仓，距网格中位 84 秒
    #   （p10 63 / p90 90）。逐点真实报价下回放按网格 + 85 秒的报价开仓（只在 replay_tick_quotes 打开时生效）
    replay_entry_lag_s: int = 85
    replay_tick_budget_day: int = 3000    # 每个回放日 5 秒精查最多用多少次配额（超了这一天剩下的只按分钟盯，并在日志里说明）
    min_entry_delta: float = 0.0          # 开仓合约 |delta| 低于此值不开仓（0 = 关闭；2026-10-12 用户决定关闭）；历史回放用真实 delta
    min_option_price: float = 0.05       # 期权价低于此值不开仓（防异常报价导致 ROI 失真）
    contracts_per_trade: int = 1
    contract_multiplier: int = 100

    stop_loss_pct: float = -35.0
    # 初始止损方式：option = 期权 ROI ≤ stop_loss_pct；underlying = 标的反向穿越正 GEX 节点（看涨地板/看跌天花板）
    #   再多 underlying_stop_buffer_pct 才止损，期权另设 disaster_stop_pct 灾难止损兜底。保本/追踪止盈两种方式相同。
    # 2026-10-12 回测 stop_und_b05 最好（+$1,042 vs 期权 -35% 的 +$240），用户确认实盘改用 underlying + 0.5%
    stop_mode: str = "underlying"
    underlying_stop_buffer_pct: float = 0.005
    disaster_stop_pct: float = -60.0
    breakeven_trigger_pct: float = 35.0
    breakeven_stop_pct: float = 0.0
    trail_trigger_pct: float = 60.0
    trail_giveback_pct: float = 20.0      # 从峰值 ROI 回撤 20 个百分点（如峰值 +80% → +60% 止盈）
    hard_take_profit_pct: float = 150.0
    # 盈利后的保护方式（实验）："option" = 现行的期权 ROI 保本/追踪；"underlying" = 期权峰值浮盈 ≥ breakeven_trigger_pct
    # 后改为按标的价格追踪：记录开仓后对我们最有利的现货价，回撤超过 underlying_trail_pct 即平仓（UNDERLYING_TRAIL）
    trail_mode: str = "option"
    underlying_trail_pct: float = 0.003
    # 连续棘轮（实验，0 = 关闭）：峰值浮盈 ≥ ratchet_start_pct 后，止损线 = ratchet_keep × 峰值 − ratchet_offset_pct（只升不降），
    # 填补"+35% 保本 / +60% 追踪"之前没有利润保护的区间。仅 trail_mode="option" 生效。
    ratchet_start_pct: float = 0.0
    ratchet_keep: float = 0.8
    ratchet_offset_pct: float = 5.5
    # 零动能时间止损（实验，0 = 关闭）：开仓满 dead_momentum_min 分钟时，若至今峰值浮盈仍 < dead_momentum_peak_pct，
    # 按当时可卖价平仓（DEAD_MOMENTUM）。只用开仓以来已发生的数据，不看未来。
    dead_momentum_min: int = 0
    dead_momentum_peak_pct: float = 5.0
    # 开仓赔率门槛（实验，0 = 关闭）：现货→目标负节点距离 ÷ 现货→止损位（正节点 + underlying_stop_buffer_pct）距离 < 此值不开仓
    min_entry_rr: float = 0.0
    direction_hit_pct: float = 15.0       # 峰值浮盈 ≥ +15% 判定方向正确

    max_open_positions: int = 8           # 同时持仓上限（2026-10-12 用户由 5 调为 8）
    max_trades_per_ticker_day: int = 2
    # 信号筛选（2026-10-12 用户要求每天只做 10–20 笔优质信号）：
    #   score = 每轮先收集所有信号，按 signal_score 从高到低填空位；first_come = 先到先得（旧行为）
    signal_ranking: str = "score"
    # 名额分配（实验，默认关闭）：max_trades_before=("12:00", 10) → 12:00 前最多开 10 笔，剩余名额留给下午；
    # max_same_direction=5 → 同方向（Call 或 Put）同时最多 5 笔，给反方向（如尾盘反弹的 Call）留位置
    max_trades_before: tuple = ("12:00", 15)   # 2026-10-15 起实盘（组合 A）：12:00 前最多 15 笔
    max_same_direction: int = 0
    max_trades_per_day: int = 25          # 2026-10-15 起实盘（组合 A）：每天最多 25 笔（旧 15）         # 每个账户每天最多开仓笔数；0 = 不限
    # 持仓满时的替换（实验，默认关闭）：新信号分数 ≥ 某持仓开仓分数 + margin，且该持仓 ROI ≤ max_roi，则平掉分数最低者换入
    rank_replace_margin: float = 0.0
    rank_replace_max_roi: float = 0.0
    min_signal_score: float = 0.5         # 评分 ≥ 此值才开仓（0–1；2026-10-12 用户定为 0.5）；0 = 不设门槛
    # 打分权重：加速燃料（负节点占比）、地板/天花板厚度（正节点占比）、贴近正节点（proximity）或远离正节点（distance，
    # 二者互为反向）、目标可达（目标距离≈1 小时波动）、节点新鲜
    score_weights: tuple = (("fuel", 0.30), ("floor", 0.20), ("proximity", 0.20), ("reach", 0.20), ("fresh", 0.10))
    reentry_cooldown_min: int = 30
    no_new_entries_before: str = "09:45"  # 开盘前 15 分钟 Heatmap 噪音大，不开新仓
    no_new_entries_after: str = "15:30"
    bl_entry_cutoff: str = "13:00"      # baseline B / S：13:00 后不开日内新仓（12/21 用户定，rules_registry: cutoff_13，12/21 生效；之前 15:00）
    # 禁止开新仓的时段（持仓照常盯市与出场），如 (("11:30", "14:30"),)。2026-10-12 用户先剔除午间，
    # 后因信号记录显示午间信号方向并不差，改回允许午间开仓，待回测 big_s05_midday 对比
    no_entry_windows: tuple = ()
    force_close_time: str = "16:00"

    # ------------------------------------------------------------------ 盘前「加速通道」形态（corridor.py）
    # 看涨：现价略高于显著正 GEX 地板，上方到下一个显著正 GEX 天花板之间以负 GEX 为主（做市商顺势加速），目标 = 天花板
    # 看跌：镜像。Heatmap 收盘后不再更新，所以用上一交易日最后一个快照即可，前一晚扫描。
    corridor_node_min_rel: float = 0.30       # "显著"节点：|GEX| ≥ 该到期最大 |GEX| 的 30%
    corridor_floor_max_dist_pct: float = 0.04 # 现价距地板（看跌为天花板）≤ 4%
    corridor_neg_share_min: float = 0.60      # 通道内负 GEX 占通道 |GEX| 的比例 ≥ 60%
    corridor_min_room_pct: float = 0.02       # 现价到目标 ≥ 2%
    corridor_max_room_pct: float = 0.25       # 现价到目标 ≤ 25%
    corridor_top_n: int = 20                  # Discord 每晚最多推送的候选数
    corridor_break_buffer_pct: float = 0.005  # 验证时现价需穿过基准（地板/天花板）再多 0.5% 才算"破位"，避免贴着节点的小波动误判

    # ------------------------------------------------------------------ 盘前研究工作流（--premarket）
    # 以下均为"待验证研究参数"，不代表已回测的最优值
    pm_rank_top_n: int = 30               # 成交量排名前 N
    pm_oi_extra_n: int = 10               # 另选 OI 变化显著的标的数
    pm_oi_min_current: float = 50_000.0   # OI 基数过小的标的不参与 OI 变化排序（避免小基数放大）
    pm_pool_cap: int = 40                 # 与 Heatmap working_set 取交集后的上限
    pm_shortlist_min: int = 10
    pm_shortlist_max: int = 15
    pm_near_dte_max: int = 7              # 0–7 DTE 近端重点
    pm_mid_dte_max: int = 30              # 8–30 DTE 冲突检查；更远仅作背景
    pm_key_walls_n: int = 3               # 首版重点观察的正 Wall 数
    pm_atr_period: int = 14
    pm_atr_distance_mult: float = 1.5     # 重点节点距现价 ≤ 1.5 × daily_atr_14
    pm_eps_spread_mult: float = 2.0       # epsilon = max(2 × spread_usd, 0.05 × daily_atr_14)
    pm_eps_atr_mult: float = 0.05
    pm_quote_max_age_s: float = 60.0      # 报价超过 60 秒降级
    pm_spread_abnormal_pct: float = 0.003 # 价差 / 中间价 > 0.3% 视为异常
    pm_bar_max_age_min: float = 10.0      # 5 分钟 K 线作为降级价格源时允许的最大滞后
    pm_node_significance: float = 0.25    # |GEX| ≥ 近端最强正节点 × 该比例，视为显著节点
    pm_space_min_atr: float = 0.5         # 运动方向上下一正节点距离 < 0.5 ATR 视为空间过近
    pm_confirm_bars: int = 2              # 开盘确认：完成的 5 分钟 K 线数量
    pm_require_flow_for_confirm: bool = False  # Flow API 修复中，暂时默认关闭。True = Flow 不可用时最多到 candidate，不标 confirmed
    pm_flow_min_effective_usd: float = 250_000.0  # 有效方向样本金额低于此值 → flow_support=unknown
    pm_flow_balance_threshold: float = 0.15   # |direction_balance| ≥ 阈值才判 bullish/bearish
    pm_flow_package_share_max: float = 0.5    # 组合占比高于此值降级
    pm_flow_single_print_share_max: float = 0.5  # 单笔占比高于此值降级
    pm_flow_trades_limit: int = 100
    pm_relvol_min_history: int = 5        # 本地归档 ≥ 5 个交易日才计算相对成交量
    pm_report_dir: str = "reports"

    # ------------------------------------------------------------------ 输出
    trades_csv: str = "trades_history.csv"
    discord_webhook_url: str = ""         # Discord 频道 Webhook（config.json 或环境变量 DISCORD_WEBHOOK_URL，不要提交 git）
    discord_heartbeat_min: int = 60       # 实盘每 N 分钟推送一次"运行中"心跳（含持仓浮盈）；0 = 关闭
    # 每日存档（archive.py）：服务端 Heatmap 历史只保留 3 个交易日
    archive_tickers: tuple = ("SPY", "QQQ", "TQQQ", "SOXL", "NVDA", "TSLA", "AAPL", "AMD", "META", "MSFT",
                              "AMZN", "GOOGL", "AVGO", "PLTR", "MSTR", "COIN", "NFLX")
    archive_max_dte: int = 7              # 存档未来 7 天内的全部到期日（另加下一个周五）
    data_dir: str = "yhs_data"
    log_level: str = "INFO"

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | None = None) -> "SystemConfig":
        cfg = cls()
        if not path:
            # 未指定 --config 时，自动读取项目目录下的 config.json（若存在）
            default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
            if os.path.exists(default):
                path = default
        if path:
            with open(path, "r", encoding="utf-8") as f:
                overrides = json.load(f)
            known = {f.name for f in fields(cls)}
            for k, v in overrides.items():
                if k not in known:
                    log.warning("配置文件中存在未知字段 %s，已忽略", k)
                    continue
                if isinstance(getattr(cfg, k), tuple) and isinstance(v, list):
                    v = tuple(tuple(x) if isinstance(x, list) else x for x in v)
                setattr(cfg, k, v)
        if not cfg.api_key:
            cfg.api_key = os.environ.get("YHS_API_KEY", "").strip()
        if not cfg.discord_webhook_url:   # 云端定时任务：密钥放在环境变量里，不放文件
            cfg.discord_webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        return cfg

    def masked_key(self) -> str:
        k = self.api_key
        if not k:
            return "(未设置)"
        return k[:8] + "…" + k[-4:] if len(k) > 14 else "****"


# ===========================================================================
# 美东时间工具（不依赖 zoneinfo/tzdata，Windows 下也可直接运行）
# 美国夏令时：3 月第二个周日 02:00 起，至 11 月第一个周日 02:00 止
# ===========================================================================
def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + dt.timedelta(days=offset + 7 * (n - 1))


def _et_offset_hours(utc_dt: dt.datetime) -> int:
    y = utc_dt.year
    dst_start = dt.datetime.combine(_nth_weekday(y, 3, 6, 2), dt.time(7, 0), dt.timezone.utc)   # 02:00 EST
    dst_end = dt.datetime.combine(_nth_weekday(y, 11, 6, 1), dt.time(6, 0), dt.timezone.utc)    # 02:00 EDT
    return -4 if dst_start <= utc_dt < dst_end else -5


def to_et(d: dt.datetime) -> dt.datetime:
    """任意带时区 datetime → 美东时间（带固定偏移 tzinfo）。naive 视为 UTC。"""
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    u = d.astimezone(dt.timezone.utc)
    return u.astimezone(dt.timezone(dt.timedelta(hours=_et_offset_hours(u))))


def et_now() -> dt.datetime:
    return to_et(dt.datetime.now(dt.timezone.utc))


def et_datetime(date: dt.date, hhmm: str) -> dt.datetime:
    """构造某交易日某美东时刻（自动判定 EDT/EST）。"""
    h, m = map(int, hhmm.split(":"))
    for off in (-4, -5):
        cand = dt.datetime.combine(date, dt.time(h, m), dt.timezone(dt.timedelta(hours=off)))
        if _et_offset_hours(cand.astimezone(dt.timezone.utc)) == off:
            return cand
    return dt.datetime.combine(date, dt.time(h, m), dt.timezone(dt.timedelta(hours=-5)))


def parse_iso(s) -> dt.datetime | None:
    """解析 ISO 时间串 / epoch 秒或微秒；失败返回 None。"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        v = float(s)
        if v > 1e14:      # 微秒
            v /= 1e6
        elif v > 1e11:    # 毫秒
            v /= 1e3
        return dt.datetime.fromtimestamp(v, dt.timezone.utc)
    try:
        t = str(s).strip().replace("Z", "+00:00")
        d = dt.datetime.fromisoformat(t)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def hhmm_to_minutes(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def minutes_of_day(d: dt.datetime) -> int:
    return d.hour * 60 + d.minute


def poll_interval_min(cfg: SystemConfig, now_et: dt.datetime) -> int:
    """自适应轮询节奏：早盘/尾盘 5 分钟，午间 12 分钟。"""
    m = minutes_of_day(now_et)
    for a, b in cfg.fast_windows:
        if hhmm_to_minutes(a) <= m < hhmm_to_minutes(b):
            return cfg.fast_poll_min
    return cfg.slow_poll_min


def setup_logging(level: str = "INFO", logfile: str | None = None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if logfile:
        os.makedirs(os.path.dirname(logfile) or ".", exist_ok=True)
        handlers.append(logging.FileHandler(logfile, encoding="utf-8"))
    # 兼容 Python 3.7：手动清理 root handlers，等价于 basicConfig(force=True)
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
    )


# =============================================================================
# NYSE 交易日历（规则生成，含提前收盘日）
# =============================================================================
def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(year, month, 1)
    return d + dt.timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> dt.date:
    d = dt.date(year, month + 1, 1) - dt.timedelta(days=1) if month < 12 else dt.date(year, 12, 31)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _easter(year: int) -> dt.date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return dt.date(year, month, day)


def _observed(d: dt.date) -> dt.date:
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


def nyse_holidays(year: int) -> dict:
    h = {}
    ny = dt.date(year, 1, 1)
    if ny.weekday() == 6:
        h[ny + dt.timedelta(days=1)] = "New Year's Day (observed)"
    elif ny.weekday() < 5:
        h[ny] = "New Year's Day"          # 周六元旦不在前一周五补休
    h[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    h[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    h[_easter(year) - dt.timedelta(days=2)] = "Good Friday"
    h[_last_weekday(year, 5, 0)] = "Memorial Day"
    if year >= 2022:
        h[_observed(dt.date(year, 6, 19))] = "Juneteenth"
    h[_observed(dt.date(year, 7, 4))] = "Independence Day"
    h[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    h[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    h[_observed(dt.date(year, 12, 25))] = "Christmas Day"
    return h


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def next_trading_day(d: dt.date) -> dt.date:
    d += dt.timedelta(days=1)
    while not is_trading_day(d):
        d += dt.timedelta(days=1)
    return d


def prev_trading_day(d: dt.date) -> dt.date:
    d -= dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def session_close_hhmm(d: dt.date) -> str:
    """13:00 提前收盘：独立日前一交易日（7/3）、感恩节次日、平安夜。"""
    thanksgiving = _nth_weekday(d.year, 11, 3, 4)
    early = {thanksgiving + dt.timedelta(days=1), dt.date(d.year, 12, 24), dt.date(d.year, 7, 3)}
    return "13:00" if d in early and is_trading_day(d) else "16:00"


def trading_dte(expiration: dt.date, today: dt.date) -> int:
    """交易日口径的 DTE：当天到期 = 0，下一个交易日到期 = 1（周五 → 周一也算 1）。"""
    if expiration < today:
        return -1
    n, d = 0, today
    while d < expiration:
        d = next_trading_day(d)
        n += 1
    return n


def expiry_candidates(day: dt.date, max_trading_dte: int | None, search: int = 10) -> list[str]:
    """历史回放/存档按顺序尝试的到期日：当天（0DTE）、下一个交易日（1DTE）……
    max_trading_dte 为 None 时向后最多探测 search 个交易日，取第一个有数据的（即最近到期）。"""
    n = search if max_trading_dte is None else min(max_trading_dte, search)
    out, d = [day], day
    for _ in range(n):
        d = next_trading_day(d)
        out.append(d)
    return [x.isoformat() for x in out]


def entry_blocked_window(cfg: "SystemConfig", t: dt.datetime) -> tuple | None:
    """t 落在 no_entry_windows 某个时段内时返回该时段 (开始, 结束)，否则 None。"""
    m = minutes_of_day(t)
    for lo, hi in cfg.no_entry_windows:
        if hhmm_to_minutes(lo) <= m < hhmm_to_minutes(hi):
            return lo, hi
    return None
