#!/bin/sh
# workers 服务健康检查：两路规范实例的 PID 必须存活。
# 换新的短暂接管窗口内，若该路存在新鲜的 /data/replace/<name>.hold 协调标记，
# 表示该路正由 web 换新流程接管（先停旧再拉新的候选试跑期 / 接管切换期），
# 此时规范 pid 可能暂时不存在，不算容器不健康。
set -u

DATA_DIR="${FORENSICS_DATA_DIR:-/data}"
NAMES="${WORKER_NAMES:-worker1 worker2}"
NOW=$(date +%s)

# 僵尸进程对 kill -0 仍可见，需按 /proc 状态字段排除 Z。
pid_alive() {
  pid="$1"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  state=$(sed 's/^.*) //' "/proc/$pid/stat" 2>/dev/null | awk '{print $1}')
  [ "$state" = "Z" ] && return 1
  return 0
}

for name in $NAMES; do
  pid=$(cat "$DATA_DIR/$name.pid" 2>/dev/null || true)
  if pid_alive "$pid"; then
    continue
  fi
  hold="$DATA_DIR/replace/$name.hold"
  if [ -f "$hold" ]; then
    mt=$(stat -c %Y "$hold" 2>/dev/null || echo 0)
    age=$((NOW - mt))
    if [ "$age" -lt 180 ]; then
      echo "channel $name is held by an active replacement (hold age ${age}s)" >&2
      continue
    fi
  fi
  echo "channel $name canonical process is down (pid=${pid:-missing})" >&2
  exit 1
done

exit 0
