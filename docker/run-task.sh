#!/bin/bash
set -euo pipefail

# 定时调度器触发时保留上游注入的 CRON_TICK_MINUTES（容器级覆写 .env），
# 并标记 RUN_SOURCE=timer（与 deploy/douyin-spark-fusion-daily.service 对齐）。
_CRON_TICK_OVERRIDE="${CRON_TICK_MINUTES:-}"
_RUN_SOURCE_OVERRIDE="${RUN_SOURCE:-timer}"
source /etc/douyin-spark-flow.env
if [[ -n "$_CRON_TICK_OVERRIDE" ]]; then
  export CRON_TICK_MINUTES="$_CRON_TICK_OVERRIDE"
fi
export RUN_SOURCE="$_RUN_SOURCE_OVERRIDE"

echo "[docker] $(date '+%Y-%m-%d %H:%M:%S') start scheduled task"
if [[ "${LEGACY_ONCE_A_DAY:-}" == "1" && "${CRON_SECOND:-}" =~ ^[0-9]+$ && "${CRON_SECOND}" -gt 0 ]]; then
  sleep "${CRON_SECOND}"
fi
cd /app
python main.py task
echo "[docker] $(date '+%Y-%m-%d %H:%M:%S') scheduled task finished"
