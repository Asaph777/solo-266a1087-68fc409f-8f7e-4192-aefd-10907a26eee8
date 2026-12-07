# 转码工作进程取证台 + 通道换新（Flask + Docker Compose）

转码队列卡住时，值班员用本页面核对两个工作进程的现场（任务号 / 已转帧数），
通过 SIGSTOP/SIGCONT 暂停/恢复进程并完成“停稳后取证”；在转码过程中还可以
选择一路通道**热调整每拍帧数（1～12）**：拉起独立候选实例试跑，候选确实转出
首帧后才接管该路，失败则清理候选并按原参数恢复，全程与取证轮次、手动
暂停/恢复互斥。

两个样例工作进程随 Docker Compose 启动，持续更新各自的 JSON 状态文件；
页面通过共享 PID 命名空间对样例进程发信号，并通过共享卷 `/data` 与看护脚本
协作完成换新协调。

## 通道换新语义（与需求逐条对应）

1. **入口**：页面“通道换新”面板的下拉只列出当前内核态为 `running`（正在转码）
   的通道，并标注 PID 与实际每拍帧数；填写**每拍帧数 1～12（整数）**与
   **候选首帧等待上限（0.5～60 秒）**。
2. **故障演练**：候选行为可选
   - `正常候选`：应在等待上限内转出首帧并接管；
   - `候选在首帧前退出`：候选写完零帧初始现场后约 0.8s 以退出码 2 自行退出，
     用于演练“候选首帧前退出 → 换新失败”；
   - `候选存活但不产首帧`：候选持续刷新零帧现场，用于演练“首帧等待超时”。
3. **全局一次只受理一次换新**：服务端 `ReplacementManager` 以运行中记录为闸，
   在途时再发起返回 `409`；页面在途期间禁用换新表单与所有通道控制按钮。
4. **最后一路正常转码保护**：
   - `新旧并行试跑`（默认，任何时候可用）：旧实例全程不停止，候选写独立的
     `/data/candidates/<rid>/` PID/现场文件；
   - `先停旧再拉新`：仅当**另一路当前确实 running** 时受理，否则 `409`；
     另一路被页面预暂停（T 态）或已退出时，页面会禁用该单选项并提示改用并行。
5. **样例实例最多同时 3 个**：受理前与拉起候选前扫描 `/proc/*/cmdline` 中
   `sample_worker.py` 的存活进程数（排除僵尸），达到 3 即拒绝；页面状态栏
   实时显示 `样例实例 n/3`。常态两路 = 2，并行试跑时旧两路 + 候选 = 3。
6. **接管前不动旧路现场**：候选使用独立 PID 文件与状态文件；规范的
   `<channel>.pid` / `<channel>.json` 在接管时刻之前绝不被改写。
7. **首帧判定**：候选进程存活、候选现场 JSON 的 `pid` 与候选一致且
   `frames_done >= 1`（每拍帧数≥1，首个节拍后即满足）才认定“确实转出首帧”。
8. **失败回滚**：接管前候选退出或等待超时 → 换新判失败：
   - 终止并回收候选、删除该候选目录与协调标记；
   - 并行模式：旧实例从未停止，继续按原参数转码（PID/现场不变）；
   - 先停旧模式：旧实例已被计划停止，服务按快照旧实例现场中的原每拍帧数
     写回 `config/<channel>.conf` 并重新拉起正式实例（带回收线程），
     随后释放 hold，看护继续守护。
9. **接管动作（仅在首帧验证后）**：
   - 新参数先落盘 `/data/config/<channel>.conf`（`FRAMES_PER_TICK=n`）；
   - 并行模式此刻才计划内 SIGTERM 旧实例（必要时 SIGKILL）；
   - 把候选的“状态路径指针”改写为规范 `<channel>.json`（候选下一拍起写规范
     现场，无需重启候选），并立即原子发布一次候选最新现场；
   - 原子改写规范 `<channel>.pid` 为候选 PID；
   - 验收 3s 内规范 PID 存活且规范现场由该 PID 写出 `frames_done>=1`。
10. **看护协作（`workers/entrypoint.sh`）**：
    - 换新期间 web 写 `/data/replace/<channel>.hold`（key=value，含 rid、
      old/candidate pid、phase、时间戳）；看护发现规范 PID 已死但 hold 新鲜
      （<180s）时**跳过自动拉起**，不把计划内停止的旧实例当故障；hold 超龄
      会被视为陈旧标记清除；
    - 看护拉起任何正式实例前读取 `config/<channel>.conf` 的每拍帧数，因此
      **换新成功后实例再退出，会按新参数拉起**；失败回滚则写回原参数；
    - 探活同时核对 `/proc/<pid>/stat` 状态，僵尸（Z）视为已退出，避免
      `kill -0` 对僵尸误判存活。
11. **互斥**：取证轮次进行中拒绝换新（`409`）；换新进行中拒绝新的暂停、
    恢复、模拟退出与取证轮次请求（`409`）。准入检查与登记都在 Flask
    `STATE.lock` 内完成，无竞态。
12. **页面展示**：每张通道卡片显示在用 PID、实际每拍帧数（来自现场 JSON 的
    `frames_per_tick`，即在用实例启动参数）、角色徽标（在用实例/候选#id）、
    任务号/已转帧/首帧时间/更新时间/预暂停状态；换新面板下方展示最近一次
    换新的结论、旧→候选 PID 与参数对照、首帧/接管用时和带相对时间戳的事件流。

## 取证采集规则（原有语义，保持不变）

1. **一次只采一轮**：服务端全局轮次锁，进行中的轮次未结束前再次发起返回 409。
2. **计时起点**：从本轮第一条暂停指令发出的时刻 `t0` 起计时，停顿上限覆盖整个轮次。
   本轮开始前就已暂停的进程不重复发 SIGSTOP，其停顿区间从 `t0` 起算。
3. **只采信停稳读数**：两路采集并发、各带独立延时；仅当某路读取瞬间该进程
   在内核中处于 stopped（T 态）时读数才有效，否则该轮判失败、报告作废。
4. **超时即失败**：到达停顿上限立刻判失败并进入恢复流程，**不等待仍在 sleep
   的慢采集线程返回**，迟到结果直接丢弃。
5. **进程退出即失败**：预检、停稳确认、采集验收三个环节均检查存活与 PID 一致性；
   样例由看护脚本自动重新拉起，PID 变更同样判退出，本轮报告作废。
6. **轮末恢复**：无论成败，立即对“本轮亲手暂停且仍存活（PID 未变）”的进程发
   SIGCONT；本轮前就暂停的进程保持暂停。
7. **实际停顿时长**：按进程在本轮时间窗内处于 stopped 的区间求和，页面逐进程展示。

## 目录结构

```
transcode-forensics/
├── docker-compose.yml        # workers + web 两服务，共享 PID 命名空间与数据卷
├── Dockerfile                # 两服务共用镜像（Flask + 样例进程脚本）
├── TESTING.md                # 实测报告（100 项 API E2E + 25 项页面驱动 + 看护日志）
├── web/
│   ├── app.py                # Flask 取证服务（信号、轮次锁、采集/超时/恢复、HTTP 接口）
│   ├── replacement.py         # 换新管理器：准入/互斥/实例计数/候选试跑/接管/回滚/hold 协议
│   ├── requirements.txt
│   └── templates/index.html  # 取证 + 换新页面（原生 JS，700ms 轮询）
├── workers/
│   ├── sample_worker.py       # 样例转码进程：任务号/帧数现场、可调每拍帧数、候选演练模式
│   ├── entrypoint.sh         # 启动两路并看护：读 config 参数、识别换新 hold、僵尸感知探活
│   ├── healthcheck.sh        # workers 容器健康检查（换新 hold 窗口内容忍短暂无主）
│   └── ...
└── run-local.sh              # 无 Docker 环境的本机联调入口
```

## Docker Compose 运行（交付方式）

```bash
cd transcode-forensics
docker compose up --build
# 打开 http://localhost:8000
```

- `workers` 服务运行两个样例进程，状态、pid、`config/`、`replace/`、`candidates/`
  全部写入共享卷 `forensics-data`（挂载于两容器 `/data`）。
- `web` 服务通过 `pid: "service:workers"` 共享 PID 命名空间：才能对样例进程发
  SIGSTOP/SIGCONT、扫描样例实例数，并从 web 容器直接拉起候选/恢复进程。
- 镜像内已包含 `web/replacement.py` 与 `workers/healthcheck.sh`；web 环境变量
  `SAMPLE_WORKER_SCRIPT=/opt/workers/sample_worker.py` 指向候选启动脚本。
- 页面“模拟进程退出”对规范实例发 SIGKILL，看护约 0.25s 内拉起；换新成功后的
  新实例退出时，看护按 `config/<name>.conf` 的新每拍帧数拉起。
- 换新期间 workers 健康检查对“存在新鲜 hold 的通道”容忍其规范 PID 暂时不在，
  避免受控换窗被误判为容器不健康。

> 本仓库开发/自测沙箱中没有 Docker 守护进程（无 `docker`/`dockerd`、无 root），
> 因此 Compose 未能在该沙箱内实际 `up`；所有运行时行为通过项目自带的
> `run-local.sh`（同一套代码、同一 `/data` 文件协议、同一宿主 PID 表）完成了
> 等价实测，详见 `TESTING.md`。Compose 文件已通过 YAML 语法与字段核对。

## 本机无 Docker 联调（实测使用的方式）

```bash
python3 -m venv /tmp/tf-venv            # 或任意已有 Flask 的环境
/tmp/tf-venv/bin/pip install flask==3.1.3
PATH=/tmp/tf-venv/bin:$PATH ./run-local.sh /tmp/forensics-data
# 默认 8000 端口，PORT 可改；Ctrl-C 退出（trap 会清理两路进程与看护）
```

## 页面操作

- 每个进程卡片可**暂停 / 恢复 / 模拟进程退出**；取证轮次或换新进行中这些按钮
  与换新表单、取证表单都会被禁用（服务端同样强制 `409`）。
- **换新面板**：选择正在转码的通道 → 填每拍帧数（1～12）与首帧等待上限 →
  选手势（另一路暂停时“先停旧”自动禁用）→ 可选候选故障演练 → “发起换新”。
- **取证面板**：配置本轮停顿上限与两路采集延时（秒），点击“开始本轮采集”后
  展示预检、读数（仅成功轮）、实际停顿时长、轮末恢复动作与事件流。

## API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 两路现场 + 最近一轮报告 + 最近一次换新 + `replacement_active` + `sample_instance_count/n` |
| POST | `/api/workers/<name>/pause` `/resume` `/kill` | 手动控制（kill=SIGKILL 演练）；轮次/换新在途返回 409 |
| POST | `/api/rounds` | 发起取证轮次（body: `pause_limit`, `delays`）；换新在途返回 409 |
| GET | `/api/rounds/<id>` | 查询单轮报告 |
| POST | `/api/replacements` | 发起换新（body: `channel`, `frames_per_tick` 1~12, `first_frame_timeout` 0.5~60, `strategy`=`parallel`\|`stop_first`, `drill`=`none`\|`exit_before_first`\|`no_first_frame`） |
| GET | `/api/replacements/<id>` | 查询单次换新记录（状态/对照/事件流） |

换新 HTTP 状态约定：参数错误 `400`；通道未知 `404`；通道非 running、
另一路未转码却选先停旧、实例数达 3、已有在途换新、取证在途等 `409`。
换新本身的业务成败在记录的 `status`（`running`/`success`/`failed`）中体现，
HTTP 受理始终为 `200`（与取证轮次一致，便于页面轮询）。

## 自测脚本

- API 全链路 E2E（100 项断言，覆盖校验/互斥/两种手势/三种候选行为/接管/回滚/
  看护按新参数重拉/实例上限/取证回归）：`/tmp/e2e_repl.py`（不在仓库内）。
- 真实页面 JS 驱动（jsdom 加载服务渲染页面、点击按钮/填表单，25 项断言）：
  `/tmp/drive_page.js`。
- 实测结果与看护日志摘录见 [`TESTING.md`](./TESTING.md)。
