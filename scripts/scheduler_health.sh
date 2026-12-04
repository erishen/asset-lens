#!/bin/sh
# asset-lens scheduler 健康检查 —— 由 compose 的 healthcheck 执行：
#   test: ["CMD", "sh", "/app/scripts/scheduler_health.sh"]
#
# 为什么不用 `kill -0 1`：那只证明 PID1 还在。循环如果卡在某次抓取里（网络无超时、
# 子进程僵住），PID1 照样活着，探针会一直报 healthy，没人知道当天任务其实没在推进。
#
# 判据（心跳文件由 scripts/scheduler_loop.sh 每轮写入，一行 "<state> <epoch>"）：
#   state=idle    —— 循环在等下一次轮询/冷却，最后一次刷新超过 SCHEDULER_MAX_IDLE 秒即异常；
#   state=running —— 任务正在执行，允许持续到 DAILY_TASK_TIMEOUT（脚本用 timeout 强杀），
#                    超过 timeout+120s 仍未结束 ⇒ timeout 自身没能收掉它，判异常。
# 只有心跳内容本身被写入，不做任何网络/数据访问，所以探针很便宜。
#
# 环境变量（与 scheduler_loop.sh 同名同默认值，compose 里注入后两者自动一致）：
#   SCHEDULER_HEARTBEAT   心跳文件（默认 /app/logs/.scheduler-heartbeat）
#   SCHEDULER_MAX_IDLE    idle 状态允许的最大无刷新秒数（默认 180）
#   DAILY_TASK_TIMEOUT    单次任务 wall-clock 上限（默认 900），用于 running 状态的宽限

set -u

HB="${SCHEDULER_HEARTBEAT:-/app/logs/.scheduler-heartbeat}"
MAX_IDLE="${SCHEDULER_MAX_IDLE:-180}"
TASK_TIMEOUT="${DAILY_TASK_TIMEOUT:-900}"

case "$MAX_IDLE" in '' | *[!0-9]*) MAX_IDLE=180 ;; esac
case "$TASK_TIMEOUT" in '' | *[!0-9]*) TASK_TIMEOUT=900 ;; esac

now=$(date +%s)

if [ ! -f "$HB" ]; then
    echo "unhealthy: 心跳文件不存在 ${HB}（循环还没起来）"
    exit 1
fi

state=""
ts=""
# shellcheck disable=SC2162
read -r state ts < "$HB" 2>/dev/null || true

case "$ts" in
'' | *[!0-9]*)
    echo "unhealthy: 心跳文件内容无法解析（$(head -c 120 "$HB" 2>/dev/null)）"
    exit 1
    ;;
esac

age=$((now - ts))
[ "$age" -lt 0 ] && age=0

if [ "$state" = "running" ]; then
    limit=$((TASK_TIMEOUT + 120))
    if [ "$age" -gt "$limit" ]; then
        echo "unhealthy: 任务已运行 ${age}s，超过上限 ${limit}s（timeout=${TASK_TIMEOUT}s 未生效？）"
        exit 1
    fi
    echo "ok: running ${age}s（上限 ${limit}s）"
    exit 0
fi

if [ "$age" -gt "$MAX_IDLE" ]; then
    echo "unhealthy: 循环已 ${age}s 未刷新（上限 ${MAX_IDLE}s）"
    exit 1
fi

echo "ok: ${state:-idle} ${age}s（上限 ${MAX_IDLE}s）"
exit 0
