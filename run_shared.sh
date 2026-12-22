#!/usr/bin/env bash
# run_shared.sh —— 同一台机器上一起跑：行情推送中转 + 本仓库实盘 + yehangshe-vince-2 信号程序（用户 2026-12-03 定）
#
# 为什么：夜航社每个账户在 /v1/stream 入口只能有 1 条连接。stream_hub.py 独占这条连接，在本机
#   ws://127.0.0.1:$PORT 提供同协议服务；本仓库实盘（B / S 盯仓）和 yehangshe-vince-2（SPX 0DTE 微结构）都连本机。
#   Flow 推送（/v1/flow/stream）：对方程序在跑时交给它（YHS_FLOW_OWNER=gex，main.py 跳过采集）；GEX_RUNNER=none 时本仓库实盘自己采集。
#
# 用法（实盘定时会话里，开盘前）：bash run_shared.sh
#   GEX_DIR        yehangshe-vince-2 的目录（默认 /home/user/gex_strategy）；不存在就只跑中转 + 本仓库实盘
#   GEX_RUNNER     none = 不启动对方程序（12/04 起每日任务用这个）；flowpulse（默认，用户 12/03 定：「微结构 + Flow Pulse」观察页，run_flowpulse.sh 的命令，日志 logs/flowpulse_<YYYYMMDD>.log）
#                  或 session（GEX A–F 信号 + 微结构 + Flow Pulse，run_session.sh 的命令，日志 logs/<YYYYMMDD>.log）
#   GEX_ENV_FILE   对方程序额外加载的环境文件（默认 $GEX_DIR/.env.local，有就 source）
#   GEX_DISCORD_WEBHOOK_URL / GEX_DISCORD_SIGNAL_WEBHOOK_URL
#                  给对方程序单独指定 Discord（不设就沿用环境里的 DISCORD_WEBHOOK_URL / DISCORD_SIGNAL_WEBHOOK_URL）
#   YHS_STREAM_HUB_PORT  中转端口（默认 8765）
# 进程号写在 live/hub.pid、live/live.pid、live/gex.pid；日志 logs/stream_hub_<日期>.log、logs/live_<日期>.log、
#   $GEX_DIR/logs/<YYYYMMDD>.log。三个进程互相独立：任何一个退出都不影响另外两个。
set -u
cd "$(dirname "$0")"
DAY=$(TZ=America/New_York date +%F)
PORT=${YHS_STREAM_HUB_PORT:-8765}
GEX_DIR=${GEX_DIR:-/home/user/gex_strategy}
GEX_RUNNER=${GEX_RUNNER:-flowpulse}
case "$GEX_RUNNER" in
  flowpulse) GEX_MOD=flowpulse.run; GEX_LOG_PREFIX=flowpulse_ ;;
  session)   GEX_MOD=gexstrat.yhs_live; GEX_LOG_PREFIX= ;;
  none)      GEX_MOD= ;;              # 12/04 用户定：停掉 Flow Pulse 观察页，只跑中转 + 本仓库实盘
  *) echo "GEX_RUNNER 只能是 flowpulse、session 或 none"; exit 1 ;;
esac
mkdir -p logs live
python3 -c 'import websockets' 2>/dev/null || pip install -q websockets >/dev/null 2>&1
python3 -c 'import websockets' || { echo "缺 websockets，无法启动中转"; exit 1; }

# 收盘 + 5 分钟（提前收盘日 13:00 → 13:05）
UNTIL=$(python3 -c "
import datetime as dt
from config import et_now, session_close_hhmm
h, m = map(int, session_close_hhmm(et_now().date()).split(':'))
t = dt.datetime(2000, 1, 1, h, m) + dt.timedelta(minutes=5)
print(t.strftime('%H:%M'))")
export YHS_STREAM_HUB_URL="ws://127.0.0.1:${PORT}"
# Flow 推送（/v1/flow/stream）每个账户只能 1 条连接：对方程序在跑时归它，本实盘不采集；GEX_RUNNER=none 时本实盘自己采集（12/04 用户定）
if [ -n "${GEX_MOD}" ] && [ -d "${GEX_DIR}" ]; then export YHS_FLOW_OWNER=gex; else unset YHS_FLOW_OWNER; fi

# 盘中补启动时，还活着的进程不再起第二份（两个实盘会重复开仓；第二个中转抢不到端口，还会盖掉 hub.pid）
alive() { [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null && tr '\0' ' ' < "/proc/$(cat "$1")/cmdline" 2>/dev/null | grep -q "$2"; }

# 1) 中转：崩了就重启，到 UNTIL 为止
if alive live/hub.pid stream_hub.py; then echo "中转已在跑（$(cat live/hub.pid)），不重复启动"; else
setsid nohup bash -c "
  while :; do
    python3 stream_hub.py --port ${PORT} --until ${UNTIL} --log-file logs/stream_hub_${DAY}.log
    [ \"\$(TZ=America/New_York date +%H:%M)\" \\> \"${UNTIL}\" ] && break
    [ \"\$(TZ=America/New_York date +%H:%M)\" = \"${UNTIL}\" ] && break
    echo \"\$(date -u +%T) stream_hub 退出，5 秒后重启\" >> logs/stream_hub_${DAY}.log
    sleep 5
  done" > /dev/null 2>&1 &
echo $! > live/hub.pid
fi

# 等中转端口就绪（最多 30 秒）
for _ in $(seq 1 30); do
  python3 -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(s.connect_ex(('127.0.0.1', ${PORT})))" && break
  sleep 1
done
python3 -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(s.connect_ex(('127.0.0.1', ${PORT})))" \
  || echo "⚠️ 中转端口 ${PORT} 30 秒内没起来；本仓库实盘会退回每分钟 REST 盯仓"

# 2) 本仓库实盘（与原来的启动命令相同，只多了 YHS_STREAM_HUB_URL）
if alive live/live.pid "main.py --live"; then echo "实盘已在跑（$(cat live/live.pid)），不重复启动"; else
setsid nohup python3 main.py --live --one-day --log-file "logs/live_${DAY}.log" --csv "live/trades_${DAY}.csv" \
  > /dev/null 2>&1 &
echo $! > live/live.pid
fi

# 3) yehangshe-vince-2 程序（默认 Flow Pulse 观察页）：与它自己的 run_flowpulse.sh / run_session.sh 相同的命令，
#    每段最多 110 分钟；退出码 2 = 收盘 / 休市；非 0 非 2 视为崩溃，一天最多重启 3 次
if [ -n "${GEX_MOD}" ] && [ -d "${GEX_DIR}" ]; then
  setsid nohup bash -c "
    cd '${GEX_DIR}'
    ENVF=\${GEX_ENV_FILE:-.env.local}
    [ -f \"\$ENVF\" ] && . \"\$ENVF\"
    [ -n \"\${GEX_DISCORD_WEBHOOK_URL:-}\" ] && export DISCORD_WEBHOOK_URL=\"\$GEX_DISCORD_WEBHOOK_URL\"
    [ -n \"\${GEX_DISCORD_SIGNAL_WEBHOOK_URL:-}\" ] && export DISCORD_SIGNAL_WEBHOOK_URL=\"\$GEX_DISCORD_SIGNAL_WEBHOOK_URL\"
    export YHS_STREAM_HUB_URL='${YHS_STREAM_HUB_URL}'
    mkdir -p signals logs
    crashes=0
    while :; do
      python3 -m ${GEX_MOD} --out-dir signals --max-minutes 110 --exit-after-close \
        >> \"logs/${GEX_LOG_PREFIX}\$(TZ=America/New_York date +%Y%m%d).log\" 2>&1
      rc=\$?
      echo \"\$(date -u +%T) runner exit code \$rc\" >> \"logs/${GEX_LOG_PREFIX}\$(TZ=America/New_York date +%Y%m%d).log\"
      [ \$rc -eq 2 ] && break
      if [ \$rc -ne 0 ]; then crashes=\$((crashes+1)); [ \$crashes -ge 3 ] && break; fi
      sleep 5
    done" > /dev/null 2>&1 &
  echo $! > live/gex.pid
  echo "已启动：中转 $(cat live/hub.pid)、实盘 $(cat live/live.pid)、${GEX_MOD} $(cat live/gex.pid)（${GEX_DIR}）；中转到美东 ${UNTIL}"
else
  rm -f live/gex.pid
  echo "已启动：中转 $(cat live/hub.pid)、实盘 $(cat live/live.pid)；信号程序未启动（GEX_RUNNER=${GEX_RUNNER}，GEX_DIR=${GEX_DIR}）；中转到美东 ${UNTIL}"
fi
