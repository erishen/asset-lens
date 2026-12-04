#!/bin/sh
# asset-lens 每日排程循环 —— 由 compose 的 scheduler 服务以只读方式挂到 /app/scripts 后执行：
#   command: ["sh", "/app/scripts/scheduler_loop.sh"]
#
# 为什么不用 `run-daily-tasks; sleep 86400`：
#   sleep 走单调时钟，宿主休眠期间不计时 ⇒ 任务越漂越晚（实测 11-24 到 11-30 之间只跑了 9 次，
#   间隔 3.7–26h）；而且每次容器重启都会立刻补跑一次，与真实时间点无关。
# 现在每 POLL 秒用墙钟（date +%s）对比当天触发时刻，不看 slept 了多久：
#   - 正常：跨过触发时刻的那次轮询触发；
#   - 宿主休眠跨过触发时刻：唤醒后第一次轮询就补跑；
#   - 容器在触发时刻之后才启动：同样立刻补跑（当天没跑过）；
#   - 当天已成功跑过再重启：标记文件显示已完成，不会重复跑。
#
# 完成标记语义：logs/.last-daily-run 只在任务 rc=0 时写入，所以「标记 = 当天真的成功跑过」。
# rc≠0 时：不写标记、按 DAILY_RETRY_MAX / DAILY_RETRY_DELAY 有限重试（默认最多 3 次、间隔 ≥15 分钟），
# 并把每次失败追加到 logs/daily-failures.log 以便事后查；达到上限后当天不再尝试，第二天重置。
#
# 单次尝试有 wall-clock 上限（DAILY_TASK_TIMEOUT，默认 900s）：超时由 timeout(1) 强杀，
# rc 为 124（TERM 成功）/137（需 -k 的 KILL 才收掉），照普通失败记录，不再出现「卡一晚」。
# 执行期间每 DAILY_PROGRESS_EVERY 秒打一行进度（默认 300s），卡住时几分钟内就能从日志看出来。
#
# 心跳：每轮把 "<state> <epoch>" 写入 logs/.scheduler-heartbeat（idle 或 running+开始时刻），
# 由 scripts/scheduler_health.sh 作为容器探针读取；PID1 活着但循环卡死/任务超时失控都会被判 unhealthy。
#
# 可覆盖的环境变量：
#   DAILY_TASK_TIME        触发时刻 HH:MM（默认 22:30，容器 TZ=Asia/Shanghai）
#   DAILY_TASK_STAMP       完成标记文件（默认 /app/logs/.last-daily-run）
#   DAILY_FAIL_LOG         失败记录（默认 /app/logs/daily-failures.log）
#   DAILY_RETRY_STATE      重试状态文件（默认 /app/logs/.daily-retry，勿手动改）
#   DAILY_RETRY_MAX        当天最多尝试次数（默认 3；设为 1 即失败即放弃当天）
#   DAILY_RETRY_DELAY      两次尝试之间的最短间隔秒数（默认 900）
#   DAILY_TASK_POLL        轮询间隔秒数（默认 60）
#   DAILY_TASK_CMD         实际执行的命令（默认 python -m asset_lens run-daily-tasks；测试时可替换）
#   DAILY_TASK_TIMEOUT     单次尝试的 wall-clock 上限秒数（默认 900；0 表示不限，不建议）
#   DAILY_PROGRESS_EVERY   运行中打进度日志的间隔秒数（默认 300）
#   SCHEDULER_HEARTBEAT    心跳文件（默认 /app/logs/.scheduler-heartbeat）

set -u

TASK_TIME="${DAILY_TASK_TIME:-22:30}"
STAMP="${DAILY_TASK_STAMP:-/app/logs/.last-daily-run}"
FAIL_LOG="${DAILY_FAIL_LOG:-/app/logs/daily-failures.log}"
RETRY_STATE="${DAILY_RETRY_STATE:-/app/logs/.daily-retry}"
RETRY_MAX="${DAILY_RETRY_MAX:-3}"
RETRY_DELAY="${DAILY_RETRY_DELAY:-900}"
POLL="${DAILY_TASK_POLL:-60}"
TASK_CMD="${DAILY_TASK_CMD:-python -m asset_lens run-daily-tasks}"
TIMEOUT="${DAILY_TASK_TIMEOUT:-900}"
PROGRESS_EVERY="${DAILY_PROGRESS_EVERY:-300}"
HEARTBEAT="${SCHEDULER_HEARTBEAT:-/app/logs/.scheduler-heartbeat}"

case "$TIMEOUT" in '' | *[!0-9]*) TIMEOUT=900 ;; esac
case "$PROGRESS_EVERY" in '' | *[!0-9]* | 0) PROGRESS_EVERY=300 ;; esac

echo "[scheduler] 固定触发时刻 ${TASK_TIME}，完成标记 ${STAMP}"
echo "[scheduler] 失败重试：每天最多 ${RETRY_MAX} 次、间隔 ≥${RETRY_DELAY}s；失败记录 ${FAIL_LOG}"
echo "[scheduler] 单次尝试上限 ${TIMEOUT}s（timeout -k 30），运行中每 ${PROGRESS_EVERY}s 打一次进度"
echo "[scheduler] 心跳文件 ${HEARTBEAT}（容器探针读它判断循环是否还在推进）"

# 只记住最后一次打印的状态，避免每 60 秒刷一遍同样的日志。
LAST_NOTE=""
note() {
    if [ "$1" != "$LAST_NOTE" ]; then
        echo "[scheduler] $2"
        LAST_NOTE="$1"
    fi
}

# 心跳：一行 "<state> <epoch>"。写失败（卷权限等）不影响排程本身，只是探针会判异常。
hb_write() {
    printf '%s %s\n' "$1" "$2" > "$HEARTBEAT" 2>/dev/null || true
}
hb_idle() { hb_write idle "$(date +%s)"; }

# RETRY_STATE 内容：一行 "YYYY-MM-DD 当天已尝试次数 最后一次尝试的 epoch 秒"。
R_DATE=""
R_COUNT=0
R_LAST=0
read_retry() {
    R_DATE=""
    R_COUNT=0
    R_LAST=0
    if [ -f "$RETRY_STATE" ]; then
        # shellcheck disable=SC2162
        read -r R_DATE R_COUNT R_LAST < "$RETRY_STATE" 2>/dev/null || true
    fi
    case "$R_COUNT" in '' | *[!0-9]*) R_COUNT=0 ;; esac
    case "$R_LAST" in '' | *[!0-9]*) R_LAST=0 ;; esac
}

hb_idle

while true; do
    today=$(date +%F)
    now=$(date +%s)

    if ! target=$(date -d "today ${TASK_TIME}" +%s 2>/dev/null); then
        echo "[scheduler] 无法解析 DAILY_TASK_TIME=${TASK_TIME}，5 分钟后重试"
        hb_idle
        sleep 300
        continue
    fi

    if [ "$now" -lt "$target" ]; then
        note "idle" "等待今日 ${TASK_TIME} 触发（现在 $(date '+%F %T')）"
    elif [ "$(cat "$STAMP" 2>/dev/null || true)" = "$today" ]; then
        note "done" "今日任务已成功完成（${STAMP} = ${today}），等待明天"
    else
        read_retry
        if [ "$R_DATE" != "$today" ]; then
            R_COUNT=0
            R_LAST=0
        fi

        if [ "$R_COUNT" -ge "$RETRY_MAX" ]; then
            note "giveup" "今日已失败 ${R_COUNT} 次，达到上限 ${RETRY_MAX}，今天不再尝试（详见 ${FAIL_LOG}）"
        elif [ "$R_COUNT" -gt 0 ] && [ "$((now - R_LAST))" -lt "$RETRY_DELAY" ]; then
            note "cooldown" "上次失败于 $((now - R_LAST)) 秒前，等满 ${RETRY_DELAY}s 后重试（已试 ${R_COUNT}/${RETRY_MAX}）"
        else
            attempt=$((R_COUNT + 1))
            LAST_NOTE="running"
            started=$(date +%s)
            hb_write running "$started"
            echo "[scheduler] Starting daily update at $(date)（第 ${attempt}/${RETRY_MAX} 次尝试，上限 ${TIMEOUT}s）"

            # 任务执行期间打印进度：heartbeat 保持 running 不动，所以探针不会因为任务慢而抖，
            # 但「到底跑到第几分钟、是不是卡住了」在 docker logs 里几分钟内就能看到。
            (
                while :; do
                    sleep "$PROGRESS_EVERY"
                    echo "[scheduler] daily update still running: $(( $(date +%s) - started ))s elapsed（上限 ${TIMEOUT}s）"
                done
            ) &
            progress_pid=$!

            # 故意不引号：DAILY_TASK_CMD 需要按空格拆成 argv。
            # timeout -k 30：先 TERM，30s 后仍未退出再 KILL，避免子进程忽略 TERM 时又卡死。
            # shellcheck disable=SC2086
            timeout -k 30 "$TIMEOUT" $TASK_CMD
            rc=$?

            kill "$progress_pid" 2>/dev/null
            wait "$progress_pid" 2>/dev/null

            took=$(($(date +%s) - started))

            if [ "$rc" -eq 0 ]; then
                echo "$today" > "$STAMP"
                rm -f "$RETRY_STATE"
                echo "[scheduler] daily update finished rc=0，耗时 ${took}s，已写完成标记 ${today}"
            else
                if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
                    echo "[scheduler] daily update TIMEOUT rc=${rc}：超过 ${TIMEOUT}s 被终止，耗时 ${took}s"
                    # 超时的行多一列 timed_out=<上限>，事后一眼看出是超时而不是抓取报错。
                    printf '%s\trc=%s\tattempt=%s/%s\tduration=%ss\ttimed_out=%ss\n' \
                        "$(date '+%F %T')" "$rc" "$attempt" "$RETRY_MAX" "$took" "$TIMEOUT" >> "$FAIL_LOG"
                else
                    printf '%s\trc=%s\tattempt=%s/%s\tduration=%ss\n' \
                        "$(date '+%F %T')" "$rc" "$attempt" "$RETRY_MAX" "$took" >> "$FAIL_LOG"
                fi
                printf '%s %s %s\n' "$today" "$attempt" "$(date +%s)" > "$RETRY_STATE"
                echo "[scheduler] daily update FAILED rc=${rc}，耗时 ${took}s；未写完成标记，${RETRY_DELAY}s 后可再试 $((RETRY_MAX - attempt)) 次"
            fi
        fi
    fi

    hb_idle
    sleep "$POLL"
done
