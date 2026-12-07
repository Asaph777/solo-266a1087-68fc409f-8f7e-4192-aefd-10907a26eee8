#!/bin/sh
# 启动并看护两个样例转码工作进程；进程退出后自动重新拉起（模拟生产侧守护）。
# 重新拉起时新的 PID 会写入 pid 文件，取证服务据此判定“进程已退出（PID 已变更）”。
#
# 换新协调（与 web/replacement.py 通过共享卷 /data 协作）：
# - 每路的实际每拍帧数保存在 /data/config/<name>.conf（FRAMES_PER_TICK=n），
#   看护拉起时读取；换新成功后 web 会写入新参数，因此“换新成功后再退出”会按新参数拉起。
# - 换新期间 web 写入 /data/replace/<name>.hold 协调标记；若规范 pid 对应的进程
#   已死且标记新鲜（<180s），说明旧实例是被换新流程计划停止的，看护不得当成故障
#   拉起旧参数实例，该路生命周期由换新流程接管。
set -u

DATA_DIR="${FORENSICS_DATA_DIR:-/data}"
mkdir -p "$DATA_DIR" "$DATA_DIR/config" "$DATA_DIR/replace"

WORKERS="${WORKER_NAMES:-worker1 worker2}"
INTERVAL="${WORKER_INTERVAL:-0.2}"

WORKER_SCRIPT="${WORKER_SCRIPT:-/opt/workers/sample_worker.py}"
HOLD_MAX_AGE=180

start_worker() {
  name="$1"
  # 默认每拍 1 帧；若该路有换新后落盘的参数配置，则按配置拉起。
  fpt="${WORKER_FRAMES_PER_TICK:-1}"
  cfg="$DATA_DIR/config/$name.conf"
  if [ -f "$cfg" ]; then
    v=$(grep '^FRAMES_PER_TICK=' "$cfg" 2>/dev/null | tail -n 1 | cut -d= -f2)
    case "$v" in
      ''|*[!0-9]*) ;;
      *) fpt="$v" ;;
    esac
  fi
  WORKER_NAME="$name" FORENSICS_DATA_DIR="$DATA_DIR" WORKER_INTERVAL="$INTERVAL" \
    WORKER_FRAMES_PER_TICK="$fpt" WORKER_ROLE="primary" \
    python3 -u "$WORKER_SCRIPT" &
  echo "started $name pid=$! frames_per_tick=$fpt at $(date -u +%FT%TZ)"
}

# 换新持有检查：返回 0 表示该路正被换新流程持有（应跳过自动拉起）。
replacement_held() {
  name="$1"
  hold="$DATA_DIR/replace/$name.hold"
  [ -f "$hold" ] || return 1
  mt=$(stat -c %Y "$hold" 2>/dev/null || echo 0)
  now=$(date +%s)
  age=$((now - mt))
  if [ "$age" -ge "$HOLD_MAX_AGE" ]; then
    echo "stale replacement hold for $name (age ${age}s >= ${HOLD_MAX_AGE}s), removing"
    rm -f "$hold"
    return 1
  fi
  return 0
}

# 探活：kill -0 对僵尸进程仍返回成功，因此再核对 /proc/<pid>/stat 的状态；
# Z（僵尸）一律视为已退出，确保 web 拉起的实例被 SIGKILL 后看护能及时重拉。
pid_alive() {
  pid="$1"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  state=$(sed 's/^.*) //' "/proc/$pid/stat" 2>/dev/null | awk '{print $1}')
  [ "$state" = "Z" ] && return 1
  return 0
}

for name in $WORKERS; do
  start_worker "$name"
done

# 等待两个 pid 文件就绪，避免看护循环在进程启动窗口内误判“已退出”
for name in $WORKERS; do
  i=0
  while [ "$i" -lt 100 ] && [ ! -s "$DATA_DIR/$name.pid" ]; do
    i=$((i + 1))
    sleep 0.05
  done
done

shutdown() {
  for name in $WORKERS; do
    pid=$(cat "$DATA_DIR/$name.pid" 2>/dev/null || echo "")
    [ -n "$pid" ] && kill -CONT "$pid" 2>/dev/null
    [ -n "$pid" ] && kill "$pid" 2>/dev/null
  done
  exit 0
}
trap shutdown TERM INT

# 看护循环：任一子进程退出则按原名称重新启动（新 pid 文件由新进程自行写入）。
# 换新持有窗口内除外：计划内停止的旧实例不能被当成故障拉起。
while true; do
  for name in $WORKERS; do
    pid=$(cat "$DATA_DIR/$name.pid" 2>/dev/null || echo "")
    if ! pid_alive "$pid"; then
      if replacement_held "$name"; then
        echo "worker $name pid=${pid:-unknown} down but replacement hold active;" \
             "skip watchdog respawn at $(date -u +%FT%TZ)"
        continue
      fi
      echo "worker $name pid=${pid:-unknown} exited, respawning at $(date -u +%FT%TZ)"
      start_worker "$name"
    fi
  done
  sleep 0.25
done
