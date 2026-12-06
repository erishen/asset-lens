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
# 这里有两轮任务，走同一条路径（run_round）：
#   1. 主任务（默认 22:30）：A 股 + 报告，run-daily-tasks。
#   2. 海外指数补抓（默认 06:30）：只刷 cache/foreign_indexes.json，update-foreign-indexes。
#      为什么需要单独一轮：主任务 22:30（北京）= 美东 09:30，正好是美股开盘那一刻，那一轮能拿到的
#      最新收盘永远是「前一交易日」；而 A 股收盘 15:00 的数据又必须由晚上那轮负责，所以不能把整轮往前挪。
#      补抓放在美股收盘（美东 16:00 ≈ 北京 04:00–05:00）之后，当天早上就把上一美东交易日的收盘落盘，
#      白天看到的海外指数因此比原来新整整一个交易日。
#      补抓是「锦上添花」的一轮：失败不重试、不写重试状态，直接等 22:30 那轮兜底（最坏情况 = 改前行为），
#      只用完成标记防止每 POLL 秒重抓。用 FOREIGN_REFRESH_TIME= 传空即可关闭。
#
# 完成标记语义：logs/.last-daily-run 只在主任务 rc=0 时写入，所以「标记 = 当天真的成功跑过」。
# rc≠0 时：不写标记、按 DAILY_RETRY_MAX / DAILY_RETRY_DELAY 有限重试（默认最多 3 次、间隔 ≥15 分钟），
# 并把每次失败追加到 logs/daily-failures.log 以便事后查；达到上限后当天不再尝试，第二天重置。
#
# 单次尝试有 wall-clock 上限（DAILY_TASK_TIMEOUT，默认 900s；补抓 300s）：超时由 timeout(1) 强杀，
# rc 为 124（TERM 成功）/137（需 -k 的 KILL 才收掉），照普通失败记录，不再出现「卡一晚」。
# 主任务执行期间每 DAILY_PROGRESS_EVERY 秒打一行进度（默认 300s），卡住时几分钟内就能从日志看出来。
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
#   DAILY_RETRY_DELAY      两次尝试之间的最短间隔秒数（默认 900，两轮共用这个冷却值）
#   DAILY_TASK_POLL        轮询间隔秒数（默认 60）
#   DAILY_TASK_CMD         实际执行的命令（默认 python -m asset_lens run-daily-tasks；测试时可替换）
#   DAILY_TASK_TIMEOUT     单次尝试的 wall-clock 上限秒数（默认 900；0 表示不限，不建议）
#   DAILY_PROGRESS_EVERY   运行中打进度日志的间隔秒数（默认 300）
#   SCHEDULER_HEARTBEAT    心跳文件（默认 /app/logs/.scheduler-heartbeat）
#   FOREIGN_REFRESH_TIME      补抓时刻 HH:MM（默认 06:30；设为空字符串即关闭补抓）
#   FOREIGN_REFRESH_CMD       补抓命令（默认 python -m asset_lens update-foreign-indexes；设为空即关闭）
#   FOREIGN_REFRESH_STAMP     补抓完成标记（默认 /app/logs/.last-foreign-refresh）
#   FOREIGN_REFRESH_TIMEOUT   补抓单次 wall-clock 上限秒数（默认 300）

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
# 用 ${X-default}（不是 :-）是为了让显式传空的 FOREIGN_REFRESH_TIME / FOREIGN_REFRESH_CMD 能关掉补抓。
FOREIGN_TIME="${FOREIGN_REFRESH_TIME-06:30}"
FOREIGN_CMD="${FOREIGN_REFRESH_CMD-python -m asset_lens update-foreign-indexes}"
FOREIGN_STAMP="${FOREIGN_REFRESH_STAMP:-/app/logs/.last-foreign-refresh}"
FOREIGN_TIMEOUT="${FOREIGN_REFRESH_TIMEOUT:-300}"

case "$TIMEOUT" in '' | *[!0-9]*) TIMEOUT=900 ;; esac
case "$PROGRESS_EVERY" in '' | *[!0-9]* | 0) PROGRESS_EVERY=300 ;; esac
case "$RETRY_MAX" in '' | *[!0-9]* | 0) RETRY_MAX=3 ;; esac
case "$RETRY_DELAY" in '' | *[!0-9]*) RETRY_DELAY=900 ;; esac
case "$FOREIGN_TIMEOUT" in '' | *[!0-9]*) FOREIGN_TIMEOUT=300 ;; esac

echo "[scheduler] 固定触发时刻 ${TASK_TIME}，完成标记 ${STAMP}"
echo "[scheduler] 失败重试：每天最多 ${RETRY_MAX} 次、间隔 ≥${RETRY_DELAY}s；失败记录 ${FAIL_LOG}"
echo "[scheduler] 单次尝试上限 ${TIMEOUT}s（timeout -k 30），运行中每 ${PROGRESS_EVERY}s 打一次进度"
echo "[scheduler] 心跳文件 ${HEARTBEAT}（容器探针读它判断循环是否还在推进）"
if [ -n "$FOREIGN_CMD" ] && [ -n "$FOREIGN_TIME" ]; then
    echo "[scheduler] 海外指数补抓时刻 ${FOREIGN_TIME}（美股收盘后，标记 ${FOREIGN_STAMP}；失败不重试，等主任务兜底）"
else
    echo "[scheduler] 海外指数补抓已关闭"
fi

# POSIX sh 没有关联数组：两轮各自的「上次打印过的状态」和「今天是否已尝试过」靠在变量名里拼 key 存取。
rvar_get() { eval "printf '%s' \"\${RV_${1}-}\""; }
rvar_set() { eval "RV_${1}=\$2"; }

# 提示去重按 key 分开记：两轮若共用同一个「上次提示」，就会每轮互相覆盖对方的记录，
# 结果每条状态在每 POLL 秒都重新打印一次（两行日志对刷）。
note() { # note <key> <state> <message>
    [ "$(rvar_get "NOTE_$1")" = "$2" ] && return 0
    echo "[scheduler] $3"
    rvar_set "NOTE_$1" "$2"
}

# 心跳：一行 "<state> <epoch>"。写失败（卷权限等）不影响排程本身，只是探针会判异常。
hb_write() {
    printf '%s %s\n' "$1" "$2" > "$HEARTBEAT" 2>/dev/null || true
}
hb_idle() { hb_write idle "$(date +%s)"; }

# 重试状态内容：一行 "YYYY-MM-DD 当天已尝试次数 最后一次尝试的 epoch 秒"。
R_DATE=""
R_COUNT=0
R_LAST=0
read_retry_file() {
    R_DATE=""
    R_COUNT=0
    R_LAST=0
    if [ -f "$1" ]; then
        # shellcheck disable=SC2162
        read -r R_DATE R_COUNT R_LAST < "$1" 2>/dev/null || true
    fi
    case "$R_COUNT" in '' | *[!0-9]*) R_COUNT=0 ;; esac
    case "$R_LAST" in '' | *[!0-9]*) R_LAST=0 ;; esac
}

# 一轮定时任务的完整流程：到期判断 → 当天是否已完成 → 重试/冷却判断 → 执行（带上限与进度）→
# 写标记或记失败。主任务与海外补抓共用这一条路径，差别只在参数和是否带重试状态。
#   key      状态键（note 去重、当日尝试记忆都按它分开）
#   label    日志里的名字
#   time     触发时刻 HH:MM；空 = 关闭该轮
#   cmd      实际命令；空 = 关闭该轮
#   stamp    完成标记文件（只在 rc=0 写）
#   state    重试状态文件；传空 = 不重试，失败后当天收手（等另一轮兜底，如海外补抓）
#   max      当天最多尝试次数
#   tmo      单次尝试的 wall-clock 上限秒数
#   progress 运行中打进度日志的间隔秒数（0 = 不打）
#   stage    失败记录里的 stage 列（空 = 不写该列，保持主任务原有行格式）
run_round() {
    rr_key=$1
    rr_label=$2
    rr_time=$3
    rr_cmd=$4
    rr_stamp=$5
    rr_state=$6
    rr_max=$7
    rr_tmo=$8
    rr_progress=$9
    shift 9
    rr_stage=${1:-}
    rr_progress_pid=""

    [ -n "$rr_cmd" ] && [ -n "$rr_time" ] || return 0

    if ! rr_target=$(date -d "today $rr_time" +%s 2>/dev/null); then
        note "$rr_key" badtime "无法解析 ${rr_label} 的触发时刻 ${rr_time}，${POLL}s 后再看"
        return 0
    fi
    [ "$NOW" -ge "$rr_target" ] || {
        note "$rr_key" idle "等待今日 ${rr_time} 触发（现在 $(date '+%F %T')）"
        return 0
    }
    [ "$(cat "$rr_stamp" 2>/dev/null || true)" = "$TODAY" ] && {
        note "$rr_key" done "${rr_label} 今日已成功完成（${rr_stamp} = ${TODAY}），等待明天"
        return 0
    }

    rr_count=0
    rr_last=0
    if [ -n "$rr_state" ]; then
        read_retry_file "$rr_state"
        [ "$R_DATE" = "$TODAY" ] || {
            R_COUNT=0
            R_LAST=0
        }
        rr_count=$R_COUNT
        rr_last=$R_LAST

        if [ "$rr_count" -ge "$rr_max" ]; then
            note "$rr_key" giveup "${rr_label} 今日已失败 ${rr_count} 次，达到上限 ${rr_max}，今天不再尝试（详见 ${FAIL_LOG}）"
            return 0
        fi
        if [ "$rr_count" -gt 0 ] && [ "$((NOW - rr_last))" -lt "$RETRY_DELAY" ]; then
            note "$rr_key" cooldown "${rr_label} 上次失败于 $((NOW - rr_last)) 秒前，等满 ${RETRY_DELAY}s 后重试（已试 ${rr_count}/${rr_max}）"
            return 0
        fi
    else
        # 不重试的一轮：失败后当天不再尝试。只记在内存里（容器重启会再试一次，成本 = 一次抓取），
        # 不为它多养一个状态文件。
        [ "$(rvar_get "TRIED_$rr_key")" = "$TODAY" ] && return 0
    fi

    rr_attempt=$((rr_count + 1))
    rvar_set "NOTE_$rr_key" running
    rr_started=$(date +%s)
    hb_write running "$rr_started"
    echo "[scheduler] Starting ${rr_label} at $(date)（第 ${rr_attempt}/${rr_max} 次尝试，上限 ${rr_tmo}s）"

    # 任务执行期间打印进度：heartbeat 保持 running 不动，所以探针不会因为任务慢而抖，
    # 但「到底跑到第几分钟、是不是卡住了」在 docker logs 里几分钟内就能看到。
    if [ "$rr_progress" -gt 0 ]; then
        (
            while :; do
                sleep "$rr_progress"
                echo "[scheduler] ${rr_label} still running: $(( $(date +%s) - rr_started ))s elapsed（上限 ${rr_tmo}s）"
            done
        ) &
        rr_progress_pid=$!
    fi

    # 故意不引号：命令需要按空格拆成 argv。
    # timeout -k 30：先 TERM，30s 后仍未退出再 KILL，避免子进程忽略 TERM 时又卡死。
    # shellcheck disable=SC2086
    timeout -k 30 "$rr_tmo" $rr_cmd
    rr_rc=$?

    if [ -n "$rr_progress_pid" ]; then
        kill "$rr_progress_pid" 2>/dev/null
        wait "$rr_progress_pid" 2>/dev/null
        rr_progress_pid=""
    fi

    rr_took=$(($(date +%s) - rr_started))
    hb_idle

    if [ "$rr_rc" -eq 0 ]; then
        echo "$TODAY" > "$rr_stamp"
        [ -n "$rr_state" ] && rm -f "$rr_state"
        # 这里不把状态置成 done：留给下一轮轮询打印一次「今日已完成，等待明天」，
        # 和改前的日志一致；note 会记住状态，所以只打一次。
        echo "[scheduler] ${rr_label} finished rc=0，耗时 ${rr_took}s，已写标记 ${TODAY}"
        return 0
    fi

    # 失败记录：stage / timed_out 只在有值时追加，主任务原有的列不变（老日志仍能按列对）。
    if [ -n "$rr_stage" ]; then
        rr_line=$(printf '%s\trc=%s\tstage=%s\tattempt=%s/%s\tduration=%ss' \
            "$(date '+%F %T')" "$rr_rc" "$rr_stage" "$rr_attempt" "$rr_max" "$rr_took")
    else
        rr_line=$(printf '%s\trc=%s\tattempt=%s/%s\tduration=%ss' \
            "$(date '+%F %T')" "$rr_rc" "$rr_attempt" "$rr_max" "$rr_took")
    fi
    case "$rr_rc" in
        124 | 137)
            # 超时的行多一列 timed_out=<上限>，事后一眼看出是超时而不是抓取报错。
            rr_line=$(printf '%s\ttimed_out=%ss' "$rr_line" "$rr_tmo")
            echo "[scheduler] ${rr_label} TIMEOUT rc=${rr_rc}：超过 ${rr_tmo}s 被终止，耗时 ${rr_took}s"
            ;;
    esac
    printf '%s\n' "$rr_line" >> "$FAIL_LOG"

    if [ -n "$rr_state" ]; then
        printf '%s %s %s\n' "$TODAY" "$rr_attempt" "$(date +%s)" > "$rr_state"
        echo "[scheduler] ${rr_label} FAILED rc=${rr_rc}，耗时 ${rr_took}s；未写完成标记，${RETRY_DELAY}s 后可再试 $((rr_max - rr_attempt)) 次"
    else
        rvar_set "TRIED_$rr_key" "$TODAY"
        echo "[scheduler] ${rr_label} FAILED rc=${rr_rc}，耗时 ${rr_took}s；未写完成标记，今天不再尝试，等主任务那一轮兜底"
    fi
}

hb_idle

while true; do
    TODAY=$(date +%F)
    NOW=$(date +%s)

    # 海外补抓在前：它要赶在美股收盘后、A 股开盘前把海外指数落盘；
    # 两轮互斥地跑（同一进程串行），主任务通常十几秒到几分钟，不影响 06:30 这一轮。
    run_round foreign "foreign index refresh" "$FOREIGN_TIME" "$FOREIGN_CMD" \
        "$FOREIGN_STAMP" "" 1 "$FOREIGN_TIMEOUT" 0 foreign
    run_round daily "daily update" "$TASK_TIME" "$TASK_CMD" \
        "$STAMP" "$RETRY_STATE" "$RETRY_MAX" "$TIMEOUT" "$PROGRESS_EVERY"

    hb_idle
    sleep "$POLL"
done
