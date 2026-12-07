#!/usr/bin/env python3
"""端到端演练：通道换新全部语义（驱动与网页相同的 HTTP API）。"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("TF_BASE", "http://127.0.0.1:8000")
DATA = os.environ.get("TF_DATA_DIR", "/tmp/tf-data")
WORKER_SCRIPT = os.environ.get(
    "TF_WORKER_SCRIPT",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "..", "workers", "sample_worker.py"))
PY = os.environ.get("TF_PYTHON", sys.executable)

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print((f"PASS  {name}" if cond else f"FAIL  {name}") + (f"  | {detail}" if detail else ""))


def req(method, path, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode())
        except Exception:
            payload = {}
        return e.code, payload


def get_status():
    return req("GET", "/api/status")[1]


def wstat(st, name):
    return next(w for w in st["workers"] if w["name"] == name)


def wait_repl(rid, timeout=40):
    t0 = time.time()
    rec = None
    while time.time() - t0 < timeout:
        _, d = req("GET", f"/api/replacements/{rid}")
        rec = d.get("replacement")
        if rec and rec["status"] != "running":
            return rec
        time.sleep(0.1)
    raise TimeoutError(f"replacement {rid} did not finish: {rec}")


def frames(name):
    with open(f"{DATA}/{name}.json") as fh:
        return json.load(fh)


def pid_file(name):
    try:
        return int(open(f"{DATA}/{name}.pid").read().strip())
    except Exception:
        return None


def hold_exists(ch):
    return os.path.exists(f"{DATA}/replace/{ch}.hold")


def cand_dir_exists(rid):
    return os.path.isdir(f"{DATA}/candidates/{rid}")


print("=" * 78)
print("场景 0：页面与参数校验")
print("=" * 78)
with urllib.request.urlopen(BASE + "/", timeout=10) as r:
    page = r.read().decode()
for marker in ["replChannel", "replFpt", "replWait", "replStartBtn",
              "exit_before_first", "no_first_frame", "新旧并行试跑",
              "先停旧再拉新", "样例实例"]:
    check(f"页面包含控件/文案 {marker}", marker in page)

code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 13, "first_frame_timeout": 5})
check("每拍帧数 13 被拒 400", code == 400, f"{code} {d.get('error')}")
code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 0, "first_frame_timeout": 5})
check("每拍帧数 0 被拒 400", code == 400, f"{code} {d.get('error')}")
code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 4.5, "first_frame_timeout": 5})
check("非整数每拍帧数被拒 400", code == 400, f"{code} {d.get('error')}")
code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 4, "first_frame_timeout": 0.1})
check("首帧等待上限越界被拒 400", code == 400, f"{code} {d.get('error')}")
code, d = req("POST", "/api/replacements",
              {"channel": "ghost", "frames_per_tick": 4, "first_frame_timeout": 5})
check("未知通道 404", code == 404, f"{code} {d.get('error')}")
code, _ = req("GET", "/api/replacements/9999")
check("未知换新记录 404", code == 404, f"code={code}")

print("=" * 78)
print("场景 A：另一路 worker2 预暂停 → 先停旧被最后一路保护拒绝；")
print("         并行 + 超时演练期间的互斥拒绝")
print("=" * 78)
code, d = req("POST", "/api/workers/worker2/pause")
check("预暂停 worker2", code == 200 and d.get("ok"), str(d))
# SIGSTOP 后内核置 T 态有极短窗口，轮询等待停稳（与页面 700ms 轮询等价）
t0 = time.time()
while time.time() - t0 < 5 and wstat(get_status(), "worker2")["proc_state"] != "stopped":
    time.sleep(0.05)
st = get_status()
check("worker2 内核态 stopped", wstat(st, "worker2")["proc_state"] == "stopped",
      wstat(st, "worker2")["proc_state"])
w2_pid_initial = wstat(st, "worker2")["pid"]

w1_pid_before = wstat(get_status(), "worker1")["pid"]
f0 = frames("worker1")["frames_done"]
time.sleep(0.6)
f1 = frames("worker1")["frames_done"]
check("对照：worker1 暂停前持续出帧", f1 != f0 or frames("worker1")["task_id"] != f0,
      f"frames {f0} -> {f1}")

code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 4, "first_frame_timeout": 5,
               "strategy": "stop_first", "drill": "none"})
check("另一路预暂停时先停旧被拒 409（最后一路保护）",
      code == 409 and "另一路 worker2" in d.get("error", ""), f"{code} {d.get('error')}")

code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 5, "first_frame_timeout": 6,
               "strategy": "parallel", "drill": "no_first_frame"})
check("并行+超时演练换新受理", code == 200 and d.get("ok"), f"{code} {d}")
rid_a = d["replacement_id"]
time.sleep(0.6)

st = get_status()
check("status 显示 replacement_active", st["replacement_active"] is True)
check("并行试跑期间实例数=3（旧w1+暂停w2+候选）",
      st["sample_instance_count"] == 3, f"count={st['sample_instance_count']}")

for method, path, body, label in [
    ("POST", "/api/workers/worker1/pause", None, "换新中暂停被拒"),
    ("POST", "/api/workers/worker1/resume", None, "换新中恢复被拒"),
    ("POST", "/api/rounds", {"pause_limit": 2,
                              "delays": {"worker1": 0, "worker2": 0}}, "换新中取证被拒"),
    ("POST", "/api/replacements",
     {"channel": "worker1", "frames_per_tick": 2, "first_frame_timeout": 3},
     "同一时间第二次换新被拒"),
    ("POST", "/api/workers/worker1/kill", None, "换新中模拟退出被拒"),
]:
    c, dd = req(method, path, body)
    check(label, c == 409, f"{c} {dd.get('error')}")

rec_a = wait_repl(rid_a, timeout=20)
check("A 换新终态 failed", rec_a["status"] == "failed", rec_a["reason"])
check("A 原因为首帧超时", "首帧等待上限" in rec_a["reason"]
      and "未观察到" in rec_a["reason"], rec_a["reason"])
check("A 候选目录已清理", not cand_dir_exists(rid_a))
check("A hold 标记已释放", not hold_exists("worker1"))
st = get_status()
w1 = wstat(st, "worker1")
check("A 旧实例 PID 未被改写", w1["pid"] == w1_pid_before,
      f"before={w1_pid_before} now={w1['pid']}")
check("A 旧实例仍按原参数 fpt=1", (w1["state"] or {}).get("frames_per_tick") == 1,
      str((w1["state"] or {}).get("frames_per_tick")))
fa = frames("worker1")["frames_done"]
time.sleep(0.6)
fb = frames("worker1")["frames_done"]
check("A 失败后 worker1 继续按原参数转码", fb != fa or frames("worker1")["task_id"] >= 1,
      f"frames {fa} -> {fb}")
check("A 实例数回落=2", get_status()["sample_instance_count"] == 2,
      f"count={get_status()['sample_instance_count']}")
print("--- A 事件流 ---")
for e in rec_a["events"]:
    print(f"  +{e['t']:>6}s {e['message']}")

print("=" * 78)
print("场景 B：另一路仍预暂停 → 并行换新，候选首帧前退出 → 失败清理、旧路不动")
print("=" * 78)
code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 3, "first_frame_timeout": 5,
               "strategy": "parallel", "drill": "exit_before_first"})
check("B 换新受理", code == 200, f"{code} {d}")
rid_b = d["replacement_id"]
rec_b = wait_repl(rid_b, timeout=20)
check("B 终态 failed", rec_b["status"] == "failed", rec_b["reason"])
check("B 原因为候选首帧前退出", "首帧前退出" in rec_b["reason"], rec_b["reason"])
check("B 候选退出码=2（演练进程约定）", rec_b["candidate_returncode"] == 2,
      f"rc={rec_b['candidate_returncode']}")
check("B 候选目录已清理", not cand_dir_exists(rid_b))
check("B hold 已释放", not hold_exists("worker1"))
w1 = wstat(get_status(), "worker1")
check("B 旧实例 PID 全程未变", w1["pid"] == w1_pid_before, f"pid={w1['pid']}")
check("B 规范现场 PID 仍是旧实例", frames("worker1")["pid"] == w1_pid_before)
check("B 规范现场参数仍为 fpt=1", frames("worker1")["frames_per_tick"] == 1)
fb0 = frames("worker1")["frames_done"]
time.sleep(0.5)
check("B 旧路持续转码", frames("worker1")["frames_done"] != fb0)
check("B 实例数=2", get_status()["sample_instance_count"] == 2)
print("--- B 事件流 ---")
for e in rec_b["events"]:
    print(f"  +{e['t']:>6}s {e['message']}")

print("=" * 78)
print("场景 C：并行换新成功（fpt=6）→ 页面在用实例切换为候选 → kill 后看护按新参数重拉")
print("=" * 78)
code, d = req("POST", "/api/replacements",
              {"channel": "worker1", "frames_per_tick": 6, "first_frame_timeout": 5,
               "strategy": "parallel", "drill": "none"})
check("C 换新受理", code == 200, f"{code} {d}")
rid_c = d["replacement_id"]
rec_c = wait_repl(rid_c, timeout=20)
check("C 终态 success", rec_c["status"] == "success", rec_c["reason"] or rec_c.get("error"))
check("C 记录了首帧用时", rec_c["first_frame_elapsed"] is not None
      and rec_c["first_frame_elapsed"] > 0, f"ff={rec_c['first_frame_elapsed']}")
check("C 候选 PID 与旧 PID 不同", rec_c["candidate_pid"] != w1_pid_before,
      f"old={w1_pid_before} cand={rec_c['candidate_pid']}")
check("C 旧 PID 快照正确", rec_c["old_pid"] == w1_pid_before)
check("C hold 已释放", not hold_exists("worker1"))
check("C 成功后候选目录保留（状态指针仍被候选使用）", cand_dir_exists(rid_c))
ptr = open(f"{DATA}/candidates/{rid_c}/statepath").read().strip()
check("C 候选状态指针已切到规范现场", ptr == f"{DATA}/worker1.json", ptr)

st = get_status()
w1 = wstat(st, "worker1")
check("C 页面状态：在用 PID=候选 PID", w1["pid"] == rec_c["candidate_pid"],
      f"page pid={w1['pid']} cand={rec_c['candidate_pid']}")
check("C 页面状态：实际每拍帧数=6", (w1["state"] or {}).get("frames_per_tick") == 6,
      str((w1["state"] or {}).get("frames_per_tick")))
check("C 规范 pid 文件=候选", pid_file("worker1") == rec_c["candidate_pid"])
sj = frames("worker1")
check("C 规范现场 pid=候选且已有帧且 fpt=6",
      sj["pid"] == rec_c["candidate_pid"] and sj["frames_done"] >= 1
      and sj["frames_per_tick"] == 6, json.dumps(sj, ensure_ascii=False))
u0 = sj["updated_at"]
time.sleep(0.7)
sj2 = frames("worker1")
check("C 接管后候选持续写现场（时间戳推进、PID 不变）",
      sj2["pid"] == rec_c["candidate_pid"] and sj2["updated_at"] > u0,
      f"updated_at {u0:.3f} -> {sj2['updated_at']:.3f}, frames={sj2['frames_done']}")
print("--- C 事件流 ---")
for e in rec_c["events"]:
    print(f"  +{e['t']:>6}s {e['message']}")

print("--- C 成功后 kill 新实例，验证回收 + 看护按新参数重拉 ---")
c, d = req("POST", "/api/workers/worker1/kill")
check("kill 新实例受理", c == 200, str(d))
new_pid = None
t0 = time.time()
while time.time() - t0 < 15:
    st = get_status()
    w1 = wstat(st, "worker1")
    if w1["pid"] and w1["pid"] != rec_c["candidate_pid"] and w1["proc_state"] == "running":
        new_pid = w1["pid"]
        break
    time.sleep(0.2)
check("C 看护已重拉 worker1（新 PID，僵尸被回收）", new_pid is not None,
      f"cand={rec_c['candidate_pid']} new_pid={new_pid}")
# 新实例现场参数可能晚一拍，轮询确认 fpt=6
new_fpt = None
t0 = time.time()
while time.time() - t0 < 8:
    new_fpt = (wstat(get_status(), "worker1")["state"] or {}).get("frames_per_tick")
    if new_fpt == 6:
        break
    time.sleep(0.2)
check("C 重拉实例按新参数 fpt=6", new_fpt == 6, f"fpt={new_fpt}")
u0 = frames("worker1")["updated_at"]
time.sleep(0.7)
check("C 重拉实例持续出帧（现场时间戳推进）", frames("worker1")["updated_at"] > u0,
      f"frames={frames('worker1')['frames_done']}")
check("C config 文件落盘 FRAMES_PER_TICK=6",
      open(f"{DATA}/config/worker1.conf").read().strip() == "FRAMES_PER_TICK=6")

print("=" * 78)
print("场景 D：恢复 worker2 → 先停旧再拉新 + 候选退出 → 看护被 hold 抑制、")
print("         服务按原参数恢复；再 kill 恢复实例验证看护按 config 重拉")
print("=" * 78)
c, d = req("POST", "/api/workers/worker2/resume")
check("恢复 worker2", c == 200, str(d))
t0 = time.time()
while time.time() - t0 < 6:
    w2 = wstat(get_status(), "worker2")
    if w2["proc_state"] == "running":
        break
    time.sleep(0.2)
w2_pid_before = wstat(get_status(), "worker2")["pid"]
check("worker2 恢复运行且 PID 与预暂停前一致", w2_pid_before == w2_pid_initial,
      f"initial={w2_pid_initial} now={w2_pid_before}")
time.sleep(0.4)

code, d = req("POST", "/api/replacements",
              {"channel": "worker2", "frames_per_tick": 7, "first_frame_timeout": 5,
               "strategy": "stop_first", "drill": "exit_before_first"})
check("D 先停旧换新受理", code == 200, f"{code} {d}")
rid_d = d["replacement_id"]
time.sleep(0.35)
check("D 换新窗口 hold 标记存在", hold_exists("worker2"))


def proc_flag(pid):
    try:
        stat = open(f"/proc/{pid}/stat").read()
        return stat[stat.rfind(")") + 2:].split()[0]
    except OSError:
        return None


old_flag = proc_flag(w2_pid_before)
check("D 旧 PID 进程已退出（不存在或僵尸 Z）", old_flag in (None, "Z"),
      f"old pid={w2_pid_before} flag={old_flag}")
check("D 规范 pid 文件在接管前仍指向旧 PID（未提前改写）",
      pid_file("worker2") == w2_pid_before, f"pidfile={pid_file('worker2')}")

rec_d = wait_repl(rid_d, timeout=20)
check("D 终态 failed（候选退出）", rec_d["status"] == "failed", rec_d["reason"])
check("D 失败后服务按原参数拉起恢复实例", rec_d.get("restored_pid") is not None,
      f"restored={rec_d.get('restored_pid')}")
# 终态后 finally 仍会释放 hold，轮询等待收敛
t0 = time.time()
while time.time() - t0 < 6 and hold_exists("worker2"):
    time.sleep(0.1)
check("D hold 已释放", not hold_exists("worker2"))
check("D 候选目录已清理", not cand_dir_exists(rid_d))
w2_pid_page = None
t0 = time.time()
while time.time() - t0 < 8:
    w2 = wstat(get_status(), "worker2")
    if w2["pid"] == rec_d["restored_pid"] and w2["proc_state"] == "running":
        w2_pid_page = w2["pid"]
        break
    time.sleep(0.15)
check("D 页面 worker2 在用 PID=恢复实例", w2_pid_page == rec_d["restored_pid"],
      f"page={wstat(get_status(), 'worker2')['pid']} restored={rec_d.get('restored_pid')}")
w2 = wstat(get_status(), "worker2")
check("D 页面 worker2 在用 PID=恢复实例", w2["pid"] == rec_d["restored_pid"],
      f"page={w2['pid']} restored={rec_d.get('restored_pid')}")
check("D 恢复实例按原参数 fpt=1", (w2["state"] or {}).get("frames_per_tick") == 1,
      f"fpt={(w2['state'] or {}).get('frames_per_tick')}")
ud0 = frames("worker2")["updated_at"]
time.sleep(0.6)
check("D 恢复实例持续转码（现场时间戳推进）", frames("worker2")["updated_at"] > ud0)
print("--- D 事件流 ---")
for e in rec_d["events"]:
    print(f"  +{e['t']:>6}s {e['message']}")

c, d = req("POST", "/api/workers/worker2/kill")
check("D kill 恢复实例", c == 200, str(d))
new2 = None
t0 = time.time()
while time.time() - t0 < 15:
    w2 = wstat(get_status(), "worker2")
    if w2["pid"] and w2["pid"] != rec_d["restored_pid"] and w2["proc_state"] == "running":
        new2 = w2["pid"]
        break
    time.sleep(0.2)
check("D 看护重拉 worker2（新 PID，僵尸被回收）", new2 is not None,
      f"restored={rec_d.get('restored_pid')} new2={new2}")
new2_fpt = None
t0 = time.time()
while time.time() - t0 < 8:
    new2_fpt = (wstat(get_status(), "worker2")["state"] or {}).get("frames_per_tick")
    if new2_fpt == 1:
        break
    time.sleep(0.2)
check("D 看护重拉按 config 原参数 fpt=1", new2_fpt == 1, f"fpt={new2_fpt}")
check("D config/worker2.conf=1（失败恢复写回原参数）",
      open(f"{DATA}/config/worker2.conf").read().strip() == "FRAMES_PER_TICK=1")

print("=" * 78)
print("场景 E：取证与换新互斥回归 + 既有取证轮次仍成功")
print("=" * 78)
c, d = req("POST", "/api/rounds",
           {"pause_limit": 4, "delays": {"worker1": 0, "worker2": 0}})
check("E 取证轮次启动", c == 200, str(d))
rid_r = d["round_id"]
c, d = req("POST", "/api/replacements",
           {"channel": "worker1", "frames_per_tick": 3, "first_frame_timeout": 3})
check("E 取证进行中换新被拒 409", c == 409 and "取证" in d.get("error", ""),
      f"{c} {d.get('error')}")
rec_r = None
t0 = time.time()
while time.time() - t0 < 20:
    _, dd = req("GET", f"/api/rounds/{rid_r}")
    rec_r = dd["round"]
    if rec_r["status"] != "running":
        break
    time.sleep(0.1)
check("E 取证轮次成功（新代码未破坏既有语义）", rec_r["status"] == "success",
      rec_r.get("reason"))
check("E 两路读数有效", bool(rec_r.get("readings"))
      and all(v.get("frames_done") is not None for v in rec_r["readings"].values()))

print("=" * 78)
print("场景 F：样例实例上限 3 的准入拦截")
print("=" * 78)
env = os.environ.copy()
env.update({"FORENSICS_DATA_DIR": DATA, "WORKER_NAME": "extra-cap",
            "WORKER_INTERVAL": "0.2", "WORKER_FRAMES_PER_TICK": "2",
            "WORKER_PID_FILE": "/tmp/tf-extra.pid",
            "WORKER_STATE_FILE": "/tmp/tf-extra.json"})
extra_log = open("/tmp/tf-extra.log", "ab")
extra = subprocess.Popen([PY, "-u", WORKER_SCRIPT], env=env,
                         stdout=extra_log, stderr=subprocess.STDOUT)
t0 = time.time()
while time.time() - t0 < 8 and not os.path.exists("/tmp/tf-extra.pid"):
    time.sleep(0.1)
time.sleep(0.4)
cnt = get_status()["sample_instance_count"]
check("F 额外实例使总数=3", cnt == 3, f"count={cnt}")
c, d = req("POST", "/api/replacements",
           {"channel": "worker1", "frames_per_tick": 2, "first_frame_timeout": 3})
check("F 已达 3 实例时换新被拒 409", c == 409 and "上限 3" in d.get("error", ""),
      f"{c} {d.get('error')}")
extra.terminate()
try:
    extra.wait(timeout=5)
except subprocess.TimeoutExpired:
    extra.kill()
time.sleep(0.6)
check("F 额外实例清理后总数回落=2", get_status()["sample_instance_count"] == 2,
      f"count={get_status()['sample_instance_count']}")

print("=" * 78)
print("场景 G：先停旧再拉新【成功】（worker2 → 每拍 9）；")
print("         候选接管后 kill，看护按新参数 9 重拉")
print("=" * 78)
w2_before_g = wstat(get_status(), "worker2")["pid"]
check("G 前置：worker1 正在转码（stop_first 另一路条件）",
      wstat(get_status(), "worker1")["proc_state"] == "running")
c, d = req("POST", "/api/replacements",
           {"channel": "worker2", "frames_per_tick": 9, "first_frame_timeout": 5,
            "strategy": "stop_first", "drill": "none"})
check("G stop_first 换新受理", c == 200, f"{c} {d}")
rid_g = d["replacement_id"]
rec_g = wait_repl(rid_g, timeout=20)
check("G 终态 success", rec_g["status"] == "success",
      rec_g.get("reason") or rec_g.get("error"))
check("G 快照旧 PID=当前 worker2", rec_g["old_pid"] == w2_before_g,
      f"old={rec_g['old_pid']} current={w2_before_g}")
check("G 候选 PID 与旧实例不同",
      bool(rec_g["candidate_pid"]) and rec_g["candidate_pid"] != w2_before_g,
      f"cand={rec_g['candidate_pid']}")
t0 = time.time()
while time.time() - t0 < 6 and hold_exists("worker2"):
    time.sleep(0.1)
check("G hold 已释放", not hold_exists("worker2"))
w2g = wstat(get_status(), "worker2")
check("G 页面在用 PID=候选且实际每拍=9",
      w2g["pid"] == rec_g["candidate_pid"]
      and (w2g["state"] or {}).get("frames_per_tick") == 9,
      f"pid={w2g['pid']} fpt={(w2g['state'] or {}).get('frames_per_tick')}")
check("G config/worker2.conf 落盘 9",
      open(f"{DATA}/config/worker2.conf").read().strip() == "FRAMES_PER_TICK=9")
print("--- G 事件流 ---")
for e in rec_g["events"]:
    print(f"  +{e['t']:>6}s {e['message']}")

c, d = req("POST", "/api/workers/worker2/kill")
check("G kill 接管候选受理", c == 200, str(d))
new2g = None
t0 = time.time()
while time.time() - t0 < 15:
    w2 = wstat(get_status(), "worker2")
    if w2["pid"] and w2["pid"] != rec_g["candidate_pid"] and w2["proc_state"] == "running":
        new2g = w2["pid"]
        break
    time.sleep(0.2)
check("G 看护重拉 worker2（新 PID）", new2g is not None,
      f"cand={rec_g['candidate_pid']} new={new2g}")
g_fpt = None
t0 = time.time()
while time.time() - t0 < 8:
    g_fpt = (wstat(get_status(), "worker2")["state"] or {}).get("frames_per_tick")
    if g_fpt == 9:
        break
    time.sleep(0.2)
check("G 看护按换新后新参数 fpt=9 拉起", g_fpt == 9, f"fpt={g_fpt}")

print("=" * 78)
passed = sum(1 for _, ok, _ in results if ok)
failed = sum(1 for _, ok, _ in results if not ok)
print(f"汇总：{passed} passed / {failed} failed / {len(results)} checks")
if failed:
    print("失败项：")
    for name, ok, detail in results:
        if not ok:
            print(f"  - {name} | {detail}")
    raise SystemExit(1)
print("ALL E2E CHECKS PASSED")
