"""通道换新（转码中热调整每拍帧数）管理。

业务语义（与需求逐条对应）：

1. 值班员在网页选择一路“正在转码”的通道，填写每拍帧数（1~12）与候选首帧
   等待上限；可选故障演练“候选首帧前退出”或“候选存活但不产首帧（超时）”。
2. 全局同一时间只受理一次换新（``ReplacementManager.active`` 为运行中记录时，
   新请求返回 409）。
3. 样例转码实例总数最多 3 个：发起候选前扫描 /proc 中 sample_worker 进程数，
   已达 3 则拒绝。
4. 两种换新手势：
   - ``parallel`` 新旧并行试跑：旧实例全程不停，候选写独立 pid/现场文件；
     候选验证首帧后才在接管时刻停旧、切换规范 PID/现场。任何时候都可用，
     包括另一路被页面预暂停的场景（此时目标路是最后一路正常转码进程，
     绝不允许先停旧）。
   - ``stop_first`` 先停旧再拉新：仅当另一路当前确实在运行（转码中）才受理；
     停旧前写 ``/data/replace/<channel>.hold`` 协调标记，看护脚本看到标记
     不会把计划内停止的旧实例当故障拉起。
5. 接管前绝不改写旧实例的规范 PID 文件（``<channel>.pid``）与规范现场文件
   （``<channel>.json``）；候选一律写 ``/data/candidates/<rid>/`` 下的独立文件。
6. 候选在首帧前退出或等待超时 → 换新失败：清理候选进程与候选文件；
   - parallel：旧实例未被停止，继续按原参数转码；
   - stop_first：旧实例已停，本服务按快照到的原每拍帧数重新拉起正式实例，
     并确保 config 仍为原参数，随后释放 hold，看护继续接管。
7. 候选存活且现场出现 ``frames_done >= 1``（确实转出首帧）才接管：
   写新参数 config（供看护日后按新参数拉起）→ 停旧（parallel）→ 候选状态
   指针切换到规范现场 → 原子改写规范 PID/现场 → 验收候选以新身份继续出帧。
8. 换新成功后若该实例再退出，看护按 ``config/<channel>.conf`` 中的新参数拉起。

与 Flask 侧的互斥（取证轮次、手动暂停/恢复）由 ``app.py`` 在 ``STATE.lock``
准入段中统一判定；本模块只负责换新自身的状态机。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

DATA_DIR = os.environ.get("FORENSICS_DATA_DIR", "/data")
WORKER_NAMES = os.environ.get("WORKER_NAMES", "worker1 worker2").split()
WORKER_INTERVAL = os.environ.get("WORKER_INTERVAL", "0.2")
WORKER_SCRIPT = os.environ.get(
    "SAMPLE_WORKER_SCRIPT", "/opt/workers/sample_worker.py")

FRAMES_MIN = 1
FRAMES_MAX = 12
WAIT_MIN = 0.5
WAIT_MAX = 60.0
MAX_SAMPLE_INSTANCES = 3
HOLD_STALE_SECONDS = 180.0

REPLACE_DIR = os.path.join(DATA_DIR, "replace")
CONFIG_DIR = os.path.join(DATA_DIR, "config")
CANDIDATE_DIR = os.path.join(DATA_DIR, "candidates")

DRILL_NONE = "none"
DRILL_EXIT_EARLY = "exit_before_first"
DRILL_NO_FRAME = "no_first_frame"
DRILLS = (DRILL_NONE, DRILL_EXIT_EARLY, DRILL_NO_FRAME)
STRATEGY_PARALLEL = "parallel"
STRATEGY_STOP_FIRST = "stop_first"
STRATEGIES = (STRATEGY_PARALLEL, STRATEGY_STOP_FIRST)


# --------------------------------------------------------------------------- #
# 低层文件 / 进程工具
# --------------------------------------------------------------------------- #
def read_pid_file(path: str) -> Optional[int]:
    try:
        with open(path, "r") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def read_json_file(path: str) -> Optional[dict[str, Any]]:
    try:
        with open(path, "r") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def atomic_write_text(path: str, text: str) -> None:
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w") as fh:
        json.dump(payload, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def process_state(pid: Optional[int]) -> str:
    """返回 running / stopped / exited（Z 僵尸等同退出），与 app.py 语义一致。"""
    if pid is None:
        return "exited"
    try:
        with open(f"/proc/{pid}/stat", "r") as fh:
            stat = fh.read()
    except OSError:
        return "exited"
    rest = stat[stat.rfind(")") + 2:].split()
    if not rest:
        return "exited"
    flag = rest[0]
    if flag == "T":
        return "stopped"
    if flag == "Z":
        return "exited"
    return "running"


def count_sample_instances() -> int:
    """统计本机（共享 PID 命名空间内）样例转码进程数。

    以 cmdline 含 ``sample_worker.py`` 为准，排除僵尸；覆盖规范实例、候选实例、
    看护拉起的恢复实例。
    """
    count = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    for entry in entries:
        if not entry.isdigit():
            continue
        pid_dir = f"/proc/{entry}"
        try:
            with open(f"{pid_dir}/cmdline", "rb") as fh:
                cmdline = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
            if "sample_worker.py" not in cmdline:
                continue
            with open(f"{pid_dir}/stat", "r") as fh:
                stat = fh.read()
            rest = stat[stat.rfind(")") + 2:].split()
            if rest and rest[0] == "Z":
                continue
            count += 1
        except OSError:
            continue
    return count


def resolve_worker_script() -> str:
    if os.path.exists(WORKER_SCRIPT):
        return WORKER_SCRIPT
    # 本机 run-local 联调时未显式配置的回退：<web>/../workers/sample_worker.py
    here = os.path.dirname(os.path.abspath(__file__))
    fallback = os.path.normpath(os.path.join(here, "..", "workers", "sample_worker.py"))
    return fallback


def config_path(channel: str) -> str:
    return os.path.join(CONFIG_DIR, f"{channel}.conf")


def hold_path(channel: str) -> str:
    return os.path.join(REPLACE_DIR, f"{channel}.hold")


def write_channel_config(channel: str, frames_per_tick: int) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    atomic_write_text(config_path(channel), f"FRAMES_PER_TICK={int(frames_per_tick)}\n")


def read_channel_config(channel: str) -> Optional[int]:
    try:
        with open(config_path(channel), "r") as fh:
            for line in fh:
                if line.startswith("FRAMES_PER_TICK="):
                    return int(line.split("=", 1)[1].strip())
    except (OSError, ValueError):
        return None
    return None


def write_hold(rec: "ReplaceRecord", phase: str) -> None:
    os.makedirs(REPLACE_DIR, exist_ok=True)
    atomic_write_text(hold_path(rec.channel),
                      f"id={rec.id}\n"
                      f"channel={rec.channel}\n"
                      f"phase={phase}\n"
                      f"old_pid={rec.old_pid or 0}\n"
                      f"candidate_pid={rec.candidate_pid or 0}\n"
                      f"frames_per_tick={rec.frames_per_tick}\n"
                      f"updated={time.time():.3f}\n")


def remove_hold(channel: str) -> None:
    try:
        os.unlink(hold_path(channel))
    except FileNotFoundError:
        pass
    except OSError:
        pass


def watch_reaper(proc: subprocess.Popen) -> None:
    """为 web 拉起的长寿命样例进程挂一个阻塞回收线程。

    换新成功后候选会成为该路的在用实例（其父进程是 Flask）。若它之后被
    SIGKILL（页面“模拟进程退出”等），内核会先把它变成僵尸，直到父进程 wait；
    看护脚本用 ``kill -0`` 探活时对僵尸仍返回成功，就会误判“实例还活着”而不
    按新参数拉起。这里用一个守护线程阻塞在 ``proc.wait()`` 上，进程一退出就
    立即回收僵尸，看护下一轮（≤0.25s）即可发现 PID 消失并按 config 新参数重拉。
    失败路径的短寿命候选仍由 ``_cleanup_candidate`` 同步终止/回收。
    """
    def _reap() -> None:
        try:
            proc.wait()
        except Exception:  # noqa: BLE001 - 回收线程不能影响进程
            pass

    threading.Thread(target=_reap, name=f"reap-pid-{proc.pid}", daemon=True).start()


# --------------------------------------------------------------------------- #
# 换新记录与管理器
# --------------------------------------------------------------------------- #
@dataclass
class ReplaceRecord:
    id: int
    channel: str
    frames_per_tick: int
    first_frame_timeout: float
    strategy: str
    drill: str
    status: str = "running"            # running / success / failed
    reason: str = ""
    error: str = ""
    t0: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0
    old_pid: Optional[int] = None
    old_frames_per_tick: Optional[int] = None
    old_proc_state: Optional[str] = None
    candidate_pid: Optional[int] = None
    candidate_returncode: Optional[int] = None
    first_frame_elapsed: Optional[float] = None
    takeover_elapsed: Optional[float] = None
    restored_pid: Optional[int] = None
    instance_count_before: Optional[int] = None
    events: list[dict[str, Any]] = field(default_factory=list)

    def log(self, message: str) -> None:
        self.events.append(
            {"t": round(time.monotonic() - self.t0, 3) if self.t0 else 0.0,
             "message": message})

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "channel": self.channel,
            "status": self.status,
            "reason": self.reason,
            "error": self.error,
            "strategy": self.strategy,
            "drill": self.drill,
            "frames_per_tick": self.frames_per_tick,
            "first_frame_timeout": self.first_frame_timeout,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "old_pid": self.old_pid,
            "old_frames_per_tick": self.old_frames_per_tick,
            "old_proc_state": self.old_proc_state,
            "candidate_pid": self.candidate_pid,
            "candidate_returncode": self.candidate_returncode,
            "first_frame_elapsed": self.first_frame_elapsed,
            "takeover_elapsed": self.takeover_elapsed,
            "restored_pid": self.restored_pid,
            "instance_count_before": self.instance_count_before,
            # 复制事件列表：后台线程可能在 JSON 编码期间追加事件
            "events": list(self.events),
        }


class ReplacementManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.counter = 0
        self.active: Optional[ReplaceRecord] = None
        for directory in (DATA_DIR, REPLACE_DIR, CONFIG_DIR, CANDIDATE_DIR):
            try:
                os.makedirs(directory, exist_ok=True)
            except OSError:
                pass

    def is_running(self) -> bool:
        rec = self.active
        return rec is not None and rec.status == "running"

    def get(self, rid: int) -> Optional[ReplaceRecord]:
        with self._lock:
            if self.active is not None and self.active.id == rid:
                return self.active
        return None

    # ------------------------------------------------------------------ #
    # 准入（由 Flask 请求线程在 STATE.lock 内调用）
    # ------------------------------------------------------------------ #
    def admit(self, body: dict[str, Any]) -> tuple[Optional[ReplaceRecord],
                                                   Optional[tuple[dict[str, Any], int]]]:
        channel = body.get("channel")
        if channel not in WORKER_NAMES:
            return None, ({"ok": False, "error": f"未知通道：{channel!r}"}, 404)

        raw_fpt = body.get("frames_per_tick")
        try:
            if isinstance(raw_fpt, bool):
                raise ValueError
            if isinstance(raw_fpt, float) and not raw_fpt.is_integer():
                raise ValueError
            fpt = int(raw_fpt)
        except (TypeError, ValueError):
            return None, ({"ok": False,
                           "error": "每拍帧数必须是 1~12 的整数"}, 400)
        if not (FRAMES_MIN <= fpt <= FRAMES_MAX):
            return None, ({"ok": False,
                           "error": f"每拍帧数需在 {FRAMES_MIN}~{FRAMES_MAX} 之间"}, 400)

        raw_wait = body.get("first_frame_timeout", 5)
        try:
            wait = float(raw_wait)
        except (TypeError, ValueError):
            return None, ({"ok": False, "error": "候选首帧等待上限必须是数字（秒）"}, 400)
        if not (WAIT_MIN <= wait <= WAIT_MAX):
            return None, ({"ok": False,
                           "error": f"候选首帧等待上限需在 {WAIT_MIN}~{WAIT_MAX} 秒之间"},
                          400)

        strategy = body.get("strategy", STRATEGY_PARALLEL)
        if strategy not in STRATEGIES:
            return None, ({"ok": False, "error": f"未知换新手势：{strategy!r}"}, 400)
        drill = body.get("drill", DRILL_NONE)
        if drill not in DRILLS:
            return None, ({"ok": False, "error": f"未知候选演练模式：{drill!r}"}, 400)

        with self._lock:
            if self.is_running():
                return None, ({"ok": False,
                               "error": "已有一路换新正在进行，同一时间只受理一次换新"},
                              409)

            # 目标路必须此刻正在转码（内核态 running；暂停/退出均不可选）
            canon_pid = read_pid_file(os.path.join(DATA_DIR, f"{channel}.pid"))
            target_state = process_state(canon_pid)
            if target_state != "running":
                return None, ({"ok": False,
                               "error": f"通道 {channel} 当前状态为 {target_state}，"
                                        f"只能对正在转码（running）的一路发起换新"},
                              409)

            # “不能主动停掉最后一路正常转码的进程”：先停旧模式要求另一路正在运行。
            others = [n for n in WORKER_NAMES if n != channel]
            if strategy == STRATEGY_STOP_FIRST:
                for other in others:
                    opid = read_pid_file(os.path.join(DATA_DIR, f"{other}.pid"))
                    ostate = process_state(opid)
                    if ostate != "running":
                        return None, ({"ok": False,
                                       "error": f"先停旧再拉新要求另一路 {other} 正在转码"
                                                f"（当前 {ostate}）；另一路暂停或退出时"
                                                f"只能选择“新旧并行试跑”"}, 409)

            # 样例实例总数上限 3
            instance_count = count_sample_instances()
            if instance_count >= MAX_SAMPLE_INSTANCES:
                return None, ({"ok": False,
                               "error": f"样例实例已达上限 {MAX_SAMPLE_INSTANCES} 个"
                                        f"（当前扫描到 {instance_count} 个），"
                                        f"请等待在途换新结束"}, 409)

            self.counter += 1
            rec = ReplaceRecord(
                id=self.counter, channel=channel, frames_per_tick=fpt,
                first_frame_timeout=wait, strategy=strategy, drill=drill,
                started_at=time.time(), instance_count_before=instance_count)
            self.active = rec

        mode_desc = {
            DRILL_NONE: "正常候选",
            DRILL_EXIT_EARLY: "故障演练：候选首帧前退出",
            DRILL_NO_FRAME: "超时演练：候选存活但不产首帧",
        }[drill]
        rec.log(f"受理换新 #{rec.id}：通道={channel}，每拍帧数 {fpt}（允许 "
                f"{FRAMES_MIN}~{FRAMES_MAX}），首帧等待上限 {wait}s，"
                f"手势={ '先停旧再拉新' if strategy == STRATEGY_STOP_FIRST else '新旧并行试跑' }，"
                f"候选={mode_desc}；当前样例实例 {instance_count}/{MAX_SAMPLE_INSTANCES}")
        rec.log("互斥校验通过：取证轮次未运行、无其他在途换新；"
                + ("另一路正在转码，允许先停旧" if strategy == STRATEGY_STOP_FIRST
                   else "并行试跑不停止旧实例，最后一路正常转码进程保护成立"))

        th = threading.Thread(target=self._run, args=(rec,),
                              name=f"replace-{rec.id}", daemon=True)
        th.start()
        return rec, None

    # ------------------------------------------------------------------ #
    # 状态机
    # ------------------------------------------------------------------ #
    def _cand_dir(self, rec: ReplaceRecord) -> str:
        return os.path.join(CANDIDATE_DIR, str(rec.id))

    def _run(self, rec: ReplaceRecord) -> None:
        rec.t0 = time.monotonic()
        cand_dir = self._cand_dir(rec)
        os.makedirs(cand_dir, exist_ok=True)
        cand_pid_file = os.path.join(cand_dir, f"{rec.channel}.pid")
        cand_state_file = os.path.join(cand_dir, f"{rec.channel}.json")
        pointer_file = os.path.join(cand_dir, "statepath")
        log_file = os.path.join(cand_dir, "candidate.log")
        canon_pid_file = os.path.join(DATA_DIR, f"{rec.channel}.pid")
        canon_state_file = os.path.join(DATA_DIR, f"{rec.channel}.json")
        proc: Optional[subprocess.Popen] = None
        promoted = False

        try:
            # ---- 快照旧实例（PID 与实际参数来自规范现场）------------------
            old_pid = read_pid_file(canon_pid_file)
            rec.old_pid = old_pid
            rec.old_proc_state = process_state(old_pid)
            old_state = read_json_file(canon_state_file) or {}
            rec.old_frames_per_tick = (
                old_state.get("frames_per_tick")
                or read_channel_config(rec.channel)
                or 1)
            rec.log(f"旧实例快照：pid={old_pid}，内核态={rec.old_proc_state}，"
                    f"实际每拍帧数={rec.old_frames_per_tick}；接管前不改动其 PID/现场文件")

            write_hold(rec, "accepted")
            rec.log(f"已写换新协调标记 {hold_path(rec.channel)}："
                    f"看护在标记新鲜期内不会把该通道计划停止的旧实例当故障拉起")

            # ---- 手势 A：先停旧再拉新（准入已保证另一路在转码）-------------
            if rec.strategy == STRATEGY_STOP_FIRST:
                self._stop_process(rec, old_pid, phase="stop_old",
                                   label="旧实例")

            # ---- 拉起候选（独立 PID/现场文件，独立参数）-------------------
            if count_sample_instances() >= MAX_SAMPLE_INSTANCES:
                raise RuntimeError(
                    f"发起候选前样例实例数已达 {MAX_SAMPLE_INSTANCES}，放弃本次换新")
            # 指针初始指向候选自己的现场文件；接管时才改写为规范现场。
            atomic_write_text(pointer_file, cand_state_file + "\n")
            proc = self._spawn_candidate(
                rec, cand_pid_file, cand_state_file, pointer_file, log_file)
            rec.candidate_pid = proc.pid
            write_hold(rec, "trial")
            rec.log(f"候选已启动：pid={proc.pid}，每拍帧数={rec.frames_per_tick}，"
                    f"候选文件={cand_dir}；开始等待首帧（上限 {rec.first_frame_timeout}s）")

            # ---- 等待“存活且确实转出首帧” --------------------------------
            ok, reason, elapsed = self._wait_first_frame(
                rec, proc, cand_state_file)
            if not ok:
                rec.reason = reason
                rec.candidate_returncode = proc.poll()
                rec.log(f"换新失败：{reason}")
                # 先清理候选；先停旧路径还要按原参数恢复通道。全部收尾完成后
                # 才把记录置为 failed，使轮询方看到终态时现场已经收敛。
                self._cleanup_candidate(proc, cand_dir)
                proc = None
                if rec.strategy == STRATEGY_STOP_FIRST:
                    self._restore_original(rec)
                else:
                    rec.log(f"并行试跑失败：旧实例 {rec.channel}(pid={rec.old_pid}) "
                            f"从未被停止，继续按原参数（每拍 {rec.old_frames_per_tick} 帧）转码")
                rec.status = "failed"
                return

            rec.first_frame_elapsed = round(elapsed, 3)
            rec.log(f"候选仍存活且已转出首帧：{elapsed:.2f}s 内候选现场 "
                    f"frames_done≥1，满足接管条件")

            # ---- 接管 ----------------------------------------------------
            self._takeover(rec, proc, pointer_file, cand_state_file,
                           canon_pid_file, canon_state_file)
            promoted = True
            rec.status = "success"
            rec.reason = (f"候选 pid={rec.candidate_pid} 已转出首帧并接管 "
                          f"{rec.channel}，实际每拍帧数切换为 {rec.frames_per_tick}")
            rec.log(f"换新成功：{rec.channel} 在用实例=候选 pid={rec.candidate_pid}，"
                    f"实际每拍帧数={rec.frames_per_tick}；"
                    f"若该实例日后退出，看护将按 config 新参数拉起")

        except Exception as exc:  # 兜底：保证清理与通道恢复
            rec.error = repr(exc)
            rec.reason = f"换新流程内部异常：{exc!r}"
            rec.log(f"换新异常：{exc!r}")
            if proc is not None and proc.poll() is None:
                self._cleanup_candidate(proc, cand_dir)
            else:
                shutil.rmtree(cand_dir, ignore_errors=True)
            if not promoted:
                # 若规范通道已无存活实例（先停旧路径 / 接管中途失败），按原参数恢复。
                canon_pid = read_pid_file(canon_pid_file)
                if process_state(canon_pid) == "exited":
                    try:
                        self._restore_original(rec)
                    except Exception as restore_exc:  # noqa: BLE001
                        rec.log(f"原参数恢复失败，等待看护按标记释放后拉起：{restore_exc!r}")
            rec.status = "failed"
        finally:
            rec.finished_at = time.time()
            remove_hold(rec.channel)
            rec.log("换新流程结束，已释放换新协调标记")

    # ------------------------------------------------------------------ #
    # 各阶段动作
    # ------------------------------------------------------------------ #
    def _spawn_candidate(self, rec: ReplaceRecord, cand_pid_file: str,
                         cand_state_file: str, pointer_file: str,
                         log_file: str) -> subprocess.Popen:
        script = resolve_worker_script()
        env = os.environ.copy()
        env.update({
            "FORENSICS_DATA_DIR": DATA_DIR,
            "WORKER_NAME": rec.channel,
            "WORKER_INTERVAL": str(WORKER_INTERVAL),
            "WORKER_FRAMES_PER_TICK": str(rec.frames_per_tick),
            "WORKER_PID_FILE": cand_pid_file,
            "WORKER_STATE_FILE": cand_state_file,
            "WORKER_STATE_PATH_POINTER": pointer_file,
            "WORKER_ROLE": "candidate",
            "REPLACEMENT_ID": str(rec.id),
            "CANDIDATE_DRILL": rec.drill,
            "CANDIDATE_DRILL_EXIT_DELAY": "0.8",
            "PYTHONUNBUFFERED": "1",
        })
        log_fh = open(log_file, "ab")  # 候选日志，便于事后核对演练行为
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", script],
                env=env, stdout=log_fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                close_fds=True)
        except Exception:
            log_fh.close()
            raise
        watch_reaper(proc)
        return proc

    def _stop_process(self, rec: ReplaceRecord, pid: Optional[int],
                      phase: str, label: str) -> None:
        write_hold(rec, phase)
        if pid is None or process_state(pid) == "exited":
            rec.log(f"{label} pid={pid} 已不存在，无需发送信号")
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            rec.log(f"{label} pid={pid} 发送 SIGTERM 时已退出")
            return
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if process_state(pid) == "exited":
                break
            time.sleep(0.05)
        if process_state(pid) != "exited":
            try:
                os.kill(pid, signal.SIGKILL)
                rec.log(f"{label} pid={pid} 未在 3s 内退出，升级 SIGKILL")
            except ProcessLookupError:
                pass
            time.sleep(0.2)
        rec.log(f"已计划内停止{label} pid={pid}（SIGTERM，必要时 SIGKILL）；"
                f"hold 标记保留，看护不会将其作为故障拉起")

    def _wait_first_frame(self, rec: ReplaceRecord,
                          proc: subprocess.Popen,
                          cand_state_file: str) -> tuple[bool, str, float]:
        started = time.monotonic()
        deadline = started + rec.first_frame_timeout
        while True:
            rc = proc.poll()
            state = read_json_file(cand_state_file)
            if (state is not None and state.get("pid") == proc.pid
                    and int(state.get("frames_done") or 0) >= 1):
                return True, "", time.monotonic() - started
            if rc is not None:
                return (False,
                        f"候选在转出首帧前退出（returncode={rc}，演练模式={rec.drill}）",
                        time.monotonic() - started)
            if time.monotonic() >= deadline:
                return (False,
                        f"候选首帧等待上限 {rec.first_frame_timeout}s 到达，"
                        f"仍未观察到 frames_done≥1（候选存活={proc.poll() is None}）",
                        rec.first_frame_timeout)
            time.sleep(0.08)

    def _cleanup_candidate(self, proc: subprocess.Popen, cand_dir: str) -> None:
        if proc.poll() is None:
            try:
                proc.terminate()  # SIGTERM
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()  # SIGKILL
                    proc.wait(timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        shutil.rmtree(cand_dir, ignore_errors=True)

    def _takeover(self, rec: ReplaceRecord, proc: subprocess.Popen,
                  pointer_file: str, cand_state_file: str,
                  canon_pid_file: str, canon_state_file: str) -> None:
        # 1) 新参数先落 config：即使此刻之后进程异常，看护也按新参数拉起。
        write_channel_config(rec.channel, rec.frames_per_tick)
        rec.log(f"新参数已写入 {config_path(rec.channel)}："
                f"FRAMES_PER_TICK={rec.frames_per_tick}")

        write_hold(rec, "takeover")

        # 2) 并行模式：候选已验证首帧，此刻才计划内停止旧实例。
        if rec.strategy == STRATEGY_PARALLEL:
            self._stop_process(rec, rec.old_pid, phase="takeover", label="旧实例")
        else:
            rec.log("先停旧模式：旧实例此前已停止，直接进入文件接管")

        # 3) 候选现场输出指针切到规范路径（候选下一拍起写 <channel>.json）。
        atomic_write_text(pointer_file, canon_state_file + "\n")

        # 4) 立即把候选最新现场原子发布到规范现场，页面无需等待下一拍。
        cand_state = read_json_file(cand_state_file)
        if cand_state is not None:
            atomic_write_json(canon_state_file, cand_state)

        # 5) 接管时刻才改写规范 PID 文件为候选 PID。
        atomic_write_text(canon_pid_file, f"{proc.pid}\n")
        rec.log(f"规范 PID 文件已改写：{canon_pid_file} → {proc.pid}")

        # 6) 接管验收：规范 PID 指向存活候选，规范现场由候选写出且已有帧。
        deadline = time.monotonic() + 3.0
        verified = False
        while time.monotonic() < deadline:
            pid_now = read_pid_file(canon_pid_file)
            if pid_now == proc.pid and process_state(proc.pid) != "exited":
                state = read_json_file(canon_state_file)
                if (state is not None and state.get("pid") == proc.pid
                        and int(state.get("frames_done") or 0) >= 1):
                    verified = True
                    break
            if proc.poll() is not None:
                raise RuntimeError(f"接管验收时候选进程已退出（rc={proc.returncode}）")
            time.sleep(0.05)
        if not verified:
            raise RuntimeError("接管验收失败：3s 内未确认候选以规范 PID/现场继续出帧")
        rec.takeover_elapsed = round(time.monotonic() - rec.t0, 3)
        rec.log(f"接管验收通过：规范现场 pid={proc.pid} 且 frames_done≥1；"
                f"接管耗时 {rec.takeover_elapsed}s（自换新受理起）")

    def _restore_original(self, rec: ReplaceRecord) -> None:
        """stop_first 失败后：按快照的原每拍帧数重新拉起该路正式实例。"""
        old_fpt = int(rec.old_frames_per_tick or 1)
        write_channel_config(rec.channel, old_fpt)
        rec.log(f"失败恢复：确保 config 为原参数 FRAMES_PER_TICK={old_fpt}")

        script = resolve_worker_script()
        env = os.environ.copy()
        env.update({
            "FORENSICS_DATA_DIR": DATA_DIR,
            "WORKER_NAME": rec.channel,
            "WORKER_INTERVAL": str(WORKER_INTERVAL),
            "WORKER_FRAMES_PER_TICK": str(old_fpt),
            "WORKER_ROLE": "primary",
            "REPLACEMENT_ID": "",
            "CANDIDATE_DRILL": DRILL_NONE,
            "PYTHONUNBUFFERED": "1",
        })
        log_path = os.path.join(REPLACE_DIR, f"restore-{rec.id}-{rec.channel}.log")
        log_fh = open(log_path, "ab")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", script], env=env,
                stdout=log_fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, close_fds=True)
        except Exception:
            log_fh.close()
            raise
        watch_reaper(proc)
        rec.restored_pid = proc.pid

        canon_pid_file = os.path.join(DATA_DIR, f"{rec.channel}.pid")
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            pid_now = read_pid_file(canon_pid_file)
            if pid_now == proc.pid and process_state(proc.pid) != "exited":
                break
            if proc.poll() is not None:
                raise RuntimeError(f"原参数恢复实例启动后退出（rc={proc.returncode}）")
            time.sleep(0.05)
        else:
            raise RuntimeError("原参数恢复实例 6s 内未写入并存活于规范 PID 文件")
        rec.log(f"已按原参数（每拍 {old_fpt} 帧）重新拉起 {rec.channel} 正式实例 "
                f"pid={proc.pid}；释放 hold 后看护将继续守护该实例")


MANAGER = ReplacementManager()
