#!/usr/bin/env python3
"""Linux 样例转码工作进程。

进程持续推进“任务号 / 已转帧数”，并以原子替换方式把现场写入 JSON 状态文件。
被 SIGSTOP 暂停时，本进程完全停止，状态文件也随之冻结；收到 SIGCONT 后继续。
状态文件即取证页面采集的现场。

为支持“通道换新”演练，本进程还支持：
- WORKER_PID_FILE / WORKER_STATE_FILE：覆盖默认的 `<NAME>.pid` / `<NAME>.json`
  （候选实例写入独立文件，接管前绝不触碰旧实例的规范 PID/现场文件）。
- WORKER_STATE_PATH_POINTER：指向一个“当前状态文件路径”指针文件；每次写现场前
  重新读取，换新接管时由服务端把指针改写为规范 `<NAME>.json`，候选进程随后即
  开始写规范现场，无需重启候选。
- WORKER_FRAMES_PER_TICK：每拍增加的帧数（页面可调 1~12，实际值会写进现场 JSON，
  页面据此显示“在用实例的实际帧数参数”）。
- CANDIDATE_DRILL：`exit_before_first`（首帧前退出，演练候选故障）或
  `no_first_frame`（存活但始终不产出首帧，演练首帧等待超时）。
"""
import json
import os
import sys
import tempfile
import time

DATA_DIR = os.environ.get("FORENSICS_DATA_DIR", "/data")
NAME = os.environ.get("WORKER_NAME", "worker1")
INTERVAL = float(os.environ.get("WORKER_INTERVAL", "0.2"))
FRAMES_PER_TASK = int(os.environ.get("WORKER_FRAMES_PER_TASK", "12"))
FRAMES_PER_TICK = int(os.environ.get("WORKER_FRAMES_PER_TICK", "1"))
ROLE = os.environ.get("WORKER_ROLE", "primary")
REPLACEMENT_ID = os.environ.get("REPLACEMENT_ID", "")
DRILL = os.environ.get("CANDIDATE_DRILL", "none")
DRILL_EXIT_DELAY = float(os.environ.get("CANDIDATE_DRILL_EXIT_DELAY", "0.8"))

DEFAULT_STATE_PATH = os.path.join(DATA_DIR, f"{NAME}.json")
DEFAULT_PID_PATH = os.path.join(DATA_DIR, f"{NAME}.pid")
STATE_PATH = os.environ.get("WORKER_STATE_FILE") or DEFAULT_STATE_PATH
PID_PATH = os.environ.get("WORKER_PID_FILE") or DEFAULT_PID_PATH
STATE_PATH_POINTER = os.environ.get("WORKER_STATE_PATH_POINTER", "")


def resolve_state_path() -> str:
    """读取指针文件得到当前现场路径；指针缺失/为空时回退到启动时的路径。"""
    if STATE_PATH_POINTER:
        try:
            with open(STATE_PATH_POINTER, "r") as fh:
                path = fh.read().strip()
            if path:
                return path
        except OSError:
            pass
    return STATE_PATH


def write_state(task_id: int, frames: int, first_frame_at: float | None) -> None:
    state_path = resolve_state_path()
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    payload = {
        "worker": NAME,
        "pid": os.getpid(),
        "task_id": task_id,
        "frames_done": frames,
        "frames_per_tick": FRAMES_PER_TICK,
        "interval": INTERVAL,
        "frames_per_task": FRAMES_PER_TASK,
        "role": ROLE,
        "replacement_id": REPLACEMENT_ID or None,
        "drill": DRILL if DRILL != "none" else None,
        "first_frame_at": first_frame_at,
        "updated_at": time.time(),
    }
    # 同目录临时文件 + os.replace，保证读取方只会看到完整 JSON
    fd, tmp = tempfile.mkstemp(prefix=f".{NAME}.", suffix=".tmp",
                               dir=os.path.dirname(state_path))
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, state_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main() -> int:
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)
    with open(PID_PATH, "w") as fh:
        fh.write(str(os.getpid()))

    # 样例进程不需要特殊信号处理：SIGSTOP/SIGCONT 不可捕获，由内核默认处理，
    # 这正是“暂停现场冻结”所依赖的语义。
    task_id = 1
    frames = 0
    first_frame_at: float | None = None
    write_state(task_id, frames, first_frame_at)

    # 故障演练：候选在转出首帧之前主动退出（换新流程应判失败并清理候选）。
    if DRILL == "exit_before_first":
        time.sleep(DRILL_EXIT_DELAY)
        sys.stderr.write(
            f"candidate drill: {NAME}(pid={os.getpid()}) exits before first frame\n")
        sys.stderr.flush()
        return 2

    while True:
        time.sleep(INTERVAL)
        if DRILL == "no_first_frame":
            # 保持存活、持续刷新零帧现场，但永远不累计帧数 → 触发首帧等待超时。
            write_state(task_id, 0, None)
            continue
        frames += FRAMES_PER_TICK
        if frames > 0 and first_frame_at is None:
            first_frame_at = time.time()
        if frames >= FRAMES_PER_TASK:
            task_id += 1
            frames = 0
        write_state(task_id, frames, first_frame_at)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
