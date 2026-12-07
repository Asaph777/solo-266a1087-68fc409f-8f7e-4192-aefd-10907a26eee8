# 实测报告：通道换新（转码中热调每拍帧数）

日期：2026-12-07。结论：**需求列出的全部行为均已在本机等价环境实测通过**
（API 全链路 100/100 断言；真实页面 JS 驱动 25/25 断言）。本沙箱没有
Docker 守护进程，`docker compose up` 无法在此实跑，原因与替代验证见末节。

## 1. 测试环境与方法

- 宿主：Linux 6.8，Python 3.11.2；独立 venv 安装 `flask==3.1.3`（与
  `web/requirements.txt` 一致）；Node v22.23.4 + `jsdom@24.1.3`。
- 启动方式（项目自带的无 Docker 联调入口，与 Compose 跑同一套
  `web/app.py`、`web/replacement.py`、`workers/sample_worker.py`、
  `workers/entrypoint.sh`，共用同一个 `/data` 目录与宿主 PID 表）：

  ```bash
  rm -rf /tmp/tf-data && mkdir -p /tmp/tf-data
  PATH=/tmp/tf-venv/bin:$PATH PORT=8000 \
    /workspace/transcode-forensics/run-local.sh /tmp/tf-data
  ```

- API E2E：`tests/e2e_replacements.py`（100 项断言，覆盖场景 0~G），
  直接调用页面所用的同一组 HTTP 接口。
- 页面驱动：`tests/drive_page.js` 用 jsdom 加载 `http://127.0.0.1:8000/`
  **服务端真实渲染的页面**，注入 `fetch`/`confirm`，真实执行页面内联 JS、
  点击卡片按钮、填写换新表单并轮询 DOM 结论（25 项断言）。
- 静态检查：三个 Python 文件 `py_compile` 通过；`entrypoint.sh`、
  `healthcheck.sh` `sh -n` 通过；`run-local.sh` `bash -n` 通过；页面内联
  JS 抽取后 `node --check` 通过；`docker-compose.yml` YAML 解析通过；
  服务日志无 Traceback / 500。

最终一次干净栈（数据目录重建）的结果：

```
E2E: 汇总：100 passed / 0 failed / 100 checks — ALL E2E CHECKS PASSED
页面驱动: PAGE DRIVE SUMMARY: 25 passed, 0 failed（进程 exit 0）
```

## 2. 题目指定的三个网页操作（实测留痕）

测试时的干净栈初始 PID：worker1=55171（fpt=1）、worker2=55173（fpt=1）。
下列编号对应最终一轮运行（E2E 输出 `e2e_final2`、页面驱动输出
`pagedrive_final2`、看护日志 `run-local6.log`）。

### 2.1 在“另一路预暂停”时换新

- 页面驱动：点击 worker2 卡片“暂停”按钮 → 卡片徽标变为 **已暂停**；
  下拉选 worker1 后，“先停旧再拉新”单选 `disabled=true`，提示原文：
  > 另一路 worker2 当前非转码中（stopped）：为保护最后一路正常转码进程，
  > “先停旧再拉新”不可用，请使用“新旧并行试跑”。
  并行单选保持可用。
- API E2E 场景 A：worker2 暂停确认 `stopped` 后，对 worker1 发
  `strategy=stop_first` → **409**：
  `先停旧再拉新要求另一路 worker2 正在转码（当前 stopped）；另一路暂停或退出时只能选择“新旧并行试跑”`。
- 同场景以 `parallel + no_first_frame(6s)` 受理（rid=1）：在途时
  `/api/status` 报 `replacement_active=true`、`sample_instance_count=3`
  （旧 worker1 + 暂停的 worker2 + 候选）；此时暂停/恢复/取证/再次换新/
  模拟退出五个请求全部 **409**；6s 超时后记录 failed（“候选首帧等待上限
  6.0s 到达，仍未观察到 frames_done≥1（候选存活=True）”），候选目录与
  hold 均清理，worker1 PID 始终 55171、现场 `frames_per_tick=1` 且持续出帧，
  实例数回落 2。

### 2.2 候选在首帧前退出

- 页面驱动（表单选“候选在首帧前退出”，每拍 4，并行）：页面换新结果渲染为
  失败：`换新 #6 · worker1：失败：候选未接管，已清理/恢复 — 候选在转出首帧前退出（returncode=2，演练模式=exit_before_first）`；
  失败后 worker1 卡片在用 PID 仍为 **55935**、实际每拍仍为 **6**（该 PID
  是此前 E2E 成功路径后看护按 fpt=6 重拉的实例），事件流渲染 8 条。
- API E2E 场景 B（rid=2，worker1，fpt=3）：候选在 **+0.891s** 退出，
  `candidate_returncode=2`，终态 failed；候选目录删除、hold 释放；
  规范 `worker1.pid`/`worker1.json` 的 PID 全程为旧实例 55171、
  `frames_per_tick=1`，旧路持续转码。
- API E2E 场景 D 还覆盖了**先停旧路径**下的候选退出（worker2 rid=4）：
  旧实例 55173 被计划停止后，看护在换新窗口内连续 4 次记录
  `worker worker2 pid=55173 down but replacement hold active; skip watchdog respawn`
  （没有把计划停止当故障拉起）；候选退出后管理器按原参数拉起恢复实例
  pid=56051（fpt=1），页面轮询到 `worker2` 在用 PID 收敛为 56051。

### 2.3 换新成功后再退出 → 按新参数重拉

- 页面驱动（#7，worker1，每拍 8，正常候选）：页面显示
  `换新 #7 · worker1：成功 … 候选 pid=56525 已转出首帧并接管 worker1，实际每拍帧数切换为 8`；
  卡片在用 PID 由 55935 切换为 **56525**、“实际每拍帧数”显示 **8 帧/拍**。
  随后在网页点击 worker1 卡片“模拟进程退出”（SIGKILL，确认框自动确认），
  页面 700ms 轮询观察到看护重拉的新 PID **56571** 且每拍仍为 **8**、
  徽标恢复“运行中”。看护日志对应：
  ```
  worker worker1 pid=56525 exited, respawning at 2026-12-07T04:03:31Z
  started worker1 pid=56571 frames_per_tick=8 at 2026-12-07T04:03:31Z
  ```
- API E2E 场景 C（并行，fpt=6）：候选 55875 首帧用时 **0.241s**，
  接管耗时 0.312s；kill 候选后看护重拉 55935，现场 `frames_per_tick=6`。
- API E2E 场景 G（**先停旧再拉新成功**，worker2，fpt=9）：旧 56105 被
  hold 保护下计划停止；候选 56183 接管后页面 PID/fpt=9、
  `config/worker2.conf=FRAMES_PER_TICK=9`；kill 后看护重拉 56228 且
  `frames_per_tick=9`：
  ```
  worker worker2 pid=56183 exited, respawning at 2026-12-07T04:03:23Z
  started worker2 pid=56228 frames_per_tick=9 at 2026-12-07T04:03:23Z
  ```
- 失败恢复后的“按原参数重拉”同样验证：D 中 kill 恢复实例 56051 后，
  看护重拉 56105 且 `frames_per_tick=1`（config 被写回原参数）。

## 3. 其余需求点的断言结果（100 项中的覆盖）

- 参数校验：fpt=13/0/4.5 → 400；等待上限 0.1s → 400；未知通道 → 404；
  未知换新记录 → 404；页面包含全部新控件与文案。
- 互斥：取证轮次进行中 POST `/api/replacements` → 409“取证轮次进行中，
  取证期间拒绝换新”；换新在途时暂停/恢复/取证/二次换新/kill 全部 409；
  既有取证轮次在新代码下仍成功（两路同时停稳读数有效）。
- 实例上限：手工再拉起一个 `sample_worker.py` 后状态计数=3，此时发起换新
  → 409“样例实例已达上限 3 个（当前扫描到 3 个）”；清理后回落 2。
- 接管前文件隔离：所有失败路径后规范 `*.pid`/`*.json` 不被候选改写
  （多处 PID/参数断言）；成功路径才在接管时刻改写规范 PID 与现场，
  候选通过状态指针无缝续写规范文件（指针内容断言为 `/tmp/tf-data/worker1.json`）。
- 页面展示：卡片“在用 PID / 实际每拍帧数 / 角色徽标 / 首帧时间”、
  下拉选项的 `pid=`/`每拍=` 标注、`样例实例 n/3` 计数、换新结论表与
  事件流均由 jsdom 断言可见。
- 服务稳定性：整轮测试期间 Flask 日志无 Traceback；158+ 次请求无 500。

## 4. 测试中发现并修复的真实问题

1. **僵尸进程导致看护不重拉（关键）**：web 容器/进程直接 Popen 的候选在
   换新成功后成为该路在用实例，其父进程是 Flask；页面 SIGKILL 后候选成为
   僵尸（实测 `4313 Z`，PPID=Flask），而看护用 `kill -0` 探活对僵尸仍
   返回成功，导致“成功后退出按新参数拉起”不触发（首轮 E2E C 暴露
   `new_pid=None`）。修复：
   - `web/replacement.py` 为每个 web 拉起的进程挂一个阻塞
     `proc.wait()` 的回收守护线程，退出即回收僵尸；失败候选仍由
     `_cleanup_candidate` 同步终止/回收；
   - `workers/entrypoint.sh` 与 `workers/healthcheck.sh` 的探活增加
     `/proc/<pid>/stat` 状态解析，`Z` 一律视为已退出（纵深防御）。
   修复后 C/D/G 与页面驱动的四次“成功后 kill → 看护重拉”均在约 1s 内完成。
2. **终态时序**：初版记录在失败收尾（清理候选、原参数恢复、释放 hold）
   完成前就置 `failed`，快速轮询可能读到未收敛中间态；改为收尾全部完成后
   才置终态（页面 700ms 轮询与 E2E 轮询均受益）。
3. **页面防重复提交**：发起换新点击后立即禁用按钮并提示“正在受理”，
   POST 失败时由 `refresh()` 按服务端状态恢复。
4. 测试脚本自身两处时序/采样问题（暂停后立即读状态的竞态、6 帧/拍与
   12 帧/任务导致帧数翻页的采样）改为轮询停稳与比较 `updated_at`。

## 5. Docker Compose 复现说明（本沙箱的限制）

本环境 `PATH` 中没有 `docker`/`docker compose`，也没有 `dockerd`/
`containerd`/`podman` 与 root 权限，因此**未能在沙箱内实际执行
`docker compose up --build`**。已完成的 Compose 侧核对：

- `docker-compose.yml` YAML 合法；web 新增
  `WORKER_INTERVAL`、`SAMPLE_WORKER_SCRIPT=/opt/workers/sample_worker.py`，
  保留 `pid: "service:workers"` 与共享卷；workers 健康检查改为
  `sh /opt/workers/healthcheck.sh`。
- `Dockerfile` 会 `COPY web`（含新 `replacement.py`）与 `COPY workers`
  （含新 `healthcheck.sh`），并 `chmod +x` 两个脚本；两服务共用同一镜像，
  web 内存在 `/opt/workers/sample_worker.py`，与管理器默认脚本路径一致。
- `.dockerignore` 不排除任何源码。

在具备 Docker 的环境中验收：

```bash
cd transcode-forensics
docker compose up --build          # http://localhost:8000
# 手工按第 2 节操作，或运行 HTTP 部分断言：
TF_BASE=http://127.0.0.1:8000 python3 -I tests/e2e_replacements.py
# 页面驱动（需 npm i jsdom）：
TF_BASE=http://127.0.0.1:8000 node tests/drive_page.js
```

注意：E2E 中涉及 `/data` 文件协议（hold/config/candidates/规范 pid）的
断言默认指向本机 `/tmp/tf-data`（run-local 布局）；Compose 使用命名卷
`forensics-data`，HTTP 类断言在端口映射后可直接运行，文件类断言可通过
`TF_DATA_DIR` 指向一个与容器共享的宿主目录（或将 compose 卷改为绑定挂载）
后运行。功能语义本身已在 run-local 下用同一套文件协议完整验证。

## 6. 未完成项 / 已知限制

1. 未在真实 Docker 守护进程中跑 `docker compose up`（沙箱缺 Docker 且无
   root）；Compose 配置仅做了静态校验与路径/协议核对。
2. 未使用真实图形浏览器（环境无 Chromium/Playwright）；页面交互由 jsdom
   执行真实渲染页脚本验证，未做视觉与多浏览器兼容性检查。
3. 换新记录与既有取证轮次一样只保存在 web 进程内存，web 重启后历史结果
   不可查；`replace/*.hold` 有 180s 陈旧兜底防止永久抑制看护。
4. 候选的“首帧前退出延时（0.8s）”与“不产首帧”演练行为为内置固定模式，
   未开放为页面参数（题目只要求可让候选在首帧前退出）。
5. 候选进程由 web 服务直接 Popen，依赖 Compose 的共享 PID 命名空间与
   同一镜像内的 worker 脚本；若未来 web/workers 拆分镜像或取消共享 PID，
   需把候选拉起改为 workers 看护按请求文件执行（hold/config 文件协议已
   具备扩展基础）。
6. 按要求未执行 git commit；全部改动在工作树中待提交。
