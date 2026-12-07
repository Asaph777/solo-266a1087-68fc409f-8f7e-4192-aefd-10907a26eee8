# 验证脚本

| 脚本 | 作用 | 运行方式 |
| --- | --- | --- |
| `e2e_replacements.py` | 换新 + 取证互斥的 API 全链路断言（100 项，场景 0~G） | 先启动服务（`../run-local.sh /tmp/tf-data` 或 `docker compose up`），再 `python3 -I e2e_replacements.py` |
| `drive_page.js` | 用 jsdom 加载服务真实渲染的页面，执行页面 JS、点击按钮/填表单，断言 DOM（25 项） | `npm install jsdom`（在本目录或任意可解析处）后 `node drive_page.js` |

环境变量（均有默认值，适配本机 run-local）：

- `TF_BASE`：服务地址，默认 `http://127.0.0.1:8000`。
- `TF_DATA_DIR`：共享数据目录（文件协议断言用），默认 `/tmp/tf-data`。
- `TF_WORKER_SCRIPT`：样例 worker 脚本路径，默认取 `../workers/sample_worker.py`。
- `TF_PYTHON`：拉起额外计数实例用的 Python，默认当前解释器 `sys.executable`。

Docker Compose 下 HTTP 断言可直接对映射的 8000 端口运行；涉及
`/data` 文件（hold/config/candidates）的断言需要让 `TF_DATA_DIR` 指向
容器命名卷对应的宿主路径，或把 compose 的 `forensics-data` 改为绑定挂载。
实测结果与证据见根目录 [`../TESTING.md`](../TESTING.md)。
