# MES 本体 Agent — 交付使用文档

> 配套方案与审计记录：`docs/05-Agent方案与交付.md`
> 仓库：<https://github.com/blush-girl-ai/ontology-test>（分支 `main`）

---

## 1. 这是什么

在**既有本体层**之上加的一个问答 Agent：

```
ontology/mes-battery.ttl          ← 本体模型（40 类 / 53 属性 / 106 实例）
        │  mes_ontology/loader.py（SHACL 校验 → 建表 → 授权 → 幂等写入）
        ▼
PostgreSQL 16  (triples 表)        ← 物化视图，1073 行
        ▲
        │  mes_ontology/store.py（SQL 通路 + Ontop SPARQL 通路，同一份数据不复制）
mes_ontology/server.py             ← MCP 收口 Server：14 个只读工具
        │  stdio
        ▼
★ mes_agent/ （本次新增）★        ← DeepSeek 驱动的 Agent + 可观测前端
```

**关键点**：Agent **不自己写 SQL、不自己解析 TTL、不自己连 PostgreSQL**。
它通过既有 MCP Server 的只读工具访问本体数据 —— 这既是需求要求的"基于这一步"，
也避免同一套本体查询被写两遍（`store.py` 是唯一 SQL 来源）。

新增能力：**可视化前端 + 运行状态与工具调用的可观测性**（这是既有 README §8 已知限制 #11 标注"本步不做"的 Agent Trace）。

---

## 2. 快速开始

### 2.1 前置

| 项 | 要求 |
| --- | --- |
| Docker | compose 起 `pg` + `ontop`（本体数据与查询端点） |
| Python | 3.11+（本机 3.13 已验证） |
| DeepSeek key | 环境变量，见 §2.3 |

```powershell
# 1) 起本体数据层
docker compose up -d
# 2) 灌库（SHACL 校验 → 建表 → 授权 → 幂等写入）
.\.venv\Scripts\python.exe -m mes_ontology.loader
# 3) 起 Agent
.\.venv\Scripts\python.exe -m mes_agent.app
```

打开 <http://127.0.0.1:8000/> 即可。

### 2.2 安装 Agent 依赖

```powershell
.\.venv\Scripts\python.exe -m pip install -e .[agent]
```

> **离线/受限网络环境**：本机 PyPI 直连不可达、镜像对 pip 的 User-Agent 返回 403，
> 详见 `docs/05-Agent方案与交付.md` §3 的完整安装步骤（解析索引 → 手动下载 wheel → `pip install --no-index --find-links`）。

### 2.3 配置密钥

Agent **只从环境变量读密钥，绝不入库**。候选按顺序**逐个试认证**：

| 优先级 | 变量 |
| --- | --- |
| 1 | `AGENT_API_KEY` |
| 2 | `AI_OPENAI_API_KEY` |
| 3 | `OPENAI_API_KEY` |
| 4 | `DEEPSEEK_API_KEY` |

```powershell
$env:AI_OPENAI_API_KEY = 'sk-...'
```

> ⚠️ **「变量有值」≠「密钥有效」**。本机实测 `DEEPSEEK_API_KEY` 存在但已失效（401），
> 有效的是 `AI_OPENAI_API_KEY`。因此 Agent 启动时会逐个候选做一次认证探测，
> 谁先通过用谁，并在日志里说明用了哪个。全部无效时报错并列出每个候选的失败原因。

### 2.4 可选配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `AGENT_MODEL` | `deepseek-flash` | 可改为 `deepseek-v4-pro`（更强更慢） |
| `AGENT_BASE_URL` | `https://api.deepseek.com/v1` | DeepSeek 兼容端点 |
| `AGENT_MAX_TOKENS` | `4096` | **别调小**：两个模型都是推理模型，token 预算被 reasoning 吃光会导致正文为空 |
| `AGENT_HOST` / `AGENT_PORT` | `127.0.0.1` / `8000` | 只监听本机；改成 `0.0.0.0` 会暴露到局域网 |

---

## 3. 前端怎么用

打开 <http://127.0.0.1:8000/>，页面分三块：

| 区域 | 内容 |
| --- | --- |
| **对话** | 左边。提问、流式回答；回答按 markdown 渲染（表格可直接看）。灰色斜体块是模型的推理过程 |
| **运行状态** | 右上角四宫格：状态（空闲/运行中/调用工具/生成中/已完成）、工具调用次数、耗时、Token 总量 |
| **工具调用时间线** | 右下角。**每一次工具调用一条**，点开看工具名、入参 JSON、出参 JSON、耗时；绿点=成功 |
| **可用工具** | 运行时从 MCP 动态发现（不硬编码） |

**试试这些问题**：

- `厂里有哪些设备？` → 会调 `entities_by_type`（含子类推理，得 7 台）
- `CELL-LOT-2612-A02 的工艺参数有哪些超差？` → 会串起 `schema_overview` → `find_entities` → `describe_entity` → `out_of_spec_params`
- `这个批次的上游物料批次有哪些？` → `trace_lot`（两路并集，6 个）

右上角「关系图 →」跳到本体关系图（`/static/view.html`，也可直接打开 `web/view.html`）。
关系图用 vis-network 原生 `layout.hierarchical` 分层布局（工单/批次 → 物料 → 产线/工位/缺陷），
右上角有 ＋ － ⤢（放大/缩小/适应窗口）与「关系名」开关。

---

## 4. HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 前端页面 |
| GET | `/api/health` | 健康检查 + 当前模型摘要（**不含密钥**） |
| GET | `/api/tools` | Agent 实际可见的工具目录（来自 MCP `list_tools`） |
| POST | `/api/chat` | 提问。body `{"question": "..."}`，响应是 `text/event-stream` |
| GET | `/api/traces` | 历史运行列表（按时间倒序） |
| GET | `/api/traces/{run_id}` | 某次运行的完整 trace（事件序列 + span） |

**SSE 事件类型**：`run_start` / `reasoning` / `message_delta` / `tool_call` / `tool_result` / `usage` / `run_end` / `error`。

> 问题走 **request body**（POST 语义），不进 URL、不进访问日志。
> 这是刻意的：浏览器原生 `EventSource` 只能 GET，无法带 body；
> 前端因此用 vendor 的 `@coderminer/fetch-event-source`（支持 POST + body + 帧解析 + 断线重连）。

---

## 5. 可观测性

### 5.1 实时

每个事件都同时携带 `type` / `seq` / `at_ms` / `data`。
`tool_call` 与 `tool_result` 按 **`call_id`** 配对，因此并行工具调用也能正确归位。

### 5.2 留痕

每次运行结束后写 `traces/<run_id>.json`（目录已 gitignore）：

```jsonc
{
  "run_id": "trace_...",
  "answer": "……最终回答……",
  "events": [ /* 完整事件序列 —— 与页面上看到的同源 */ ],
  "spans":  [ /* SDK span 摘要：模型调用、工具调用等补充细节 */ ]
}
```

> **主叙事是 `events`**（SSE 推给浏览器的就是它，页面显示的也是它）；
> `spans` 是补充索引，提供事件里没有的结构化细节，不是第二份互相矛盾的事实来源。

> **落盘时序保证**：trace 在 `run_end` 事件**推送之前**就已经写到盘上 ——
> 客户端收到 `run_end` 的那一刻，`GET /api/traces` 就能查到本次运行，不存在竞态。
> （实测 `run_end` 产出时 SDK span 已全部导出完毕，因此提前落盘不会丢 span；
> 该不变量由 `tests/agent_test.py` 的 A6 用例守住。）

---

## 6. 安全边界

| 层 | 措施 |
| --- | --- |
| 数据只读 | Agent 只能经 14 个**只读**工具访问数据（9 个业务语义 + 5 个 schema 语义）；**不新增任何写工具** |
| 工具收口 | 对话面用官方 `ToolFilterStatic` 只暴露 **12 个模板工具**；`readonly_sql` / `sparql_query` 两个裸查询逃生舱不进对话（留给人工排障） |
| 密钥 | 只从环境变量读；不入库、不进日志、不进 `/api/health` 响应 |
| 网络 | 默认只监听 `127.0.0.1`，不上公网 |
| 前端 XSS | 回答用 `marked` 渲染后经 `DOMPurify` 消毒（本体值理论上可含 HTML） |

> **为什么屏蔽两个逃生舱**：实测放开后模型会**自发**调用 `sparql_query`；
> 而两路语义不等价 —— 裸 SQL 查 `rdf:type = mes:Equipment` 得 **0 条**（Equipment 无直接实例），
> Ontop 的 `entities_by_type` 得 **7 条**（含子类推理）。同一问题两种口径，是明确的错误来源。

---

## 7. 测试

```powershell
# 既有测试（回归）
.\.venv\Scripts\python.exe -m pytest tests/ -v
# 只跑本体一致性（TTL 层，不连库）
.\.venv\Scripts\python.exe tests\ontology_test.py
# 只跑 Agent 端到端
.\.venv\Scripts\python.exe tests\agent_test.py
```

> ⚠️ **跑 `pytest tests/` 前注意基线**：`tests/loader_test.py` 用的是**工作树里的**
> `ontology/mes-battery.ttl`，且灌库是「只增不删」。如果工作树的 TTL 与库内基线
> （1073 行）不一致，这条测试会把库漂到 TTL 的行数并因 1073 断言失败而退出。
> 验证基线请用**干净 worktree**（TTL 与库内一致），或先
> `python -m mes_ontology.loader --ttl <基线TTL> --reset` 恢复。
>
> ℹ️ **pytest 只收集包装层**：`pyproject.toml` 里钉了 `python_files = ["test_suite.py"]`。
> 原因：pytest 8 的默认 `python_files` 含 `*_test.py`，会在**收集期导入**这些脚本并执行它们的
> 模块级 `main()`（`loader_test` 于是提前 TRUNCATE 重灌，基线不一致时直接 `INTERNALERROR`）；
> pytest 9 又改了默认值，两版行为不一致。钉死收集范围后，CI 行为不再随 pytest 版本漂移，
> 任何 `tests/test_*.py` 临时脚本也不会被直接导入（例如带本机绝对路径的那种）。
>
> 📌 `tests/ontology_test.py`（T18 本体一致性）由 `tests/test_suite.py` 以**子进程**方式跑，
> 与其它脚本同源；它只读 TTL、不连数据库，因此排在最前面，不受灌库顺序影响。

`tests/agent_test.py` 覆盖：

| 用例 | 断言 |
| --- | --- |
| A0 | 对话面只暴露 12 个模板工具，两个逃生舱不可见 |
| A1 | 事件序列完整（`run_start` → … → `run_end`） |
| A2 | 工具调用按 `call_id` 正确配对；带工具名、入参、耗时；usage > 0 |
| A3 | 回答非空且**来自本体数据**（设备台数 = 7） |
| A4 | trace 落盘，含完整事件序列与 span 摘要 |
| A5 | 本地 span processor 确实收到回调（证明没用 `set_tracing_disabled`） |
| A6 | HTTP 层不变量：客户端收到 `run_end` 时 trace **已在盘上**（无落盘竞态） |

**没有密钥时自动 SKIP 并以 0 退出** —— 因此可以安全地纳入 CI（CI job 无密钥是常态）。
这也是 `tests/agent_test.py` 把 `agents` / `openai` 的 import 放在 `main()` 里的原因：
pytest 默认会收集 `*_test.py` 并在**导入期**执行本文件，模块级 import 重依赖会让 CI 收集期直接 ImportError。

---

## 8. 目录

```
mes_agent/
  config.py    环境变量与密钥回退（逐个试认证）、模型/端点/端口
  agent.py     组装 Agent（DeepSeek + MCPServerStdio）+ 事件翻译
  events.py    事件模型（run_start/reasoning/message_delta/tool_call/tool_result/usage/run_end/error）
  traces.py    LocalSpanProcessor（官方基类子类）+ TraceWriter（JSON 落盘）
  app.py       Starlette 应用：路由 + SSE + 静态页
web/
  agent.html   前端页面（对话 / 运行状态 / 工具调用时间线）
  agent.js     前端逻辑（fetch-event-source + marked + DOMPurify）
  theme.css    与 web/view.html 共用的深色主题变量
  vendor/      fetch-event-source 3.1.0 · marked 18.4.4 · dompurify 3.5.2（均为上游原版）
tests/
  agent_test.py  Agent 端到端测试
docs/
  05-Agent方案与交付.md   方案 + 反手搓审计全记录
```

---

## 9. 已知限制

1. **`deepseek-flash` 也会推理**：两个 DeepSeek 模型都是 reasoning 模型，先流式吐 `reasoning_content` 再吐正文。
   `max_tokens` 调小会让推理吃光预算、正文为空（默认 4096 是实测安全值）。
2. **工具耗时是近似值**：SDK 事件不带时间戳，耗时由前后两个事件的时间差推算（含排队与调度开销）。
3. **trace 全量留在内存直到落盘**：单轮事件量级为几十条，无界增长风险不存在；但**超长单轮**（数千次工具调用）会占用可观内存。
4. **`traces/` 不做清理**：运行久了会累积文件，需要时手工删。
5. **vendor 库随仓库分发**：`web/vendor/` 下三个库是上游原版（MIT / MPL-2.0 OR Apache-2.0），
   `fetch-event-source.js` 仅改 1 行 ESM import 说明符（浏览器原生 ESM 必须带扩展名）—— 重新 vendor 时务必保留。
6. **本地单用户**：MCP 连接在整个进程内复用，span 收集用"取用前清空"避免跨轮混入 —— 并发多用户场景需另行设计。
7. **`web/view.html` 仍依赖 cdnjs 的 vis-network**（README §8 限制 #7，既有问题，本次未动 CDN 依赖）；
   Agent 页面的三个前端库已本地化，不继承该风险。
   关系图的**布局与取景**本次已修好（原生 hierarchical 分层布局 + `fit({minZoomLevel})` 保底缩放），
   但 vis-network 本体仍需从 CDN 加载。

---

## 10. 反手搓审计记录

完整记录见 `docs/05-Agent方案与交付.md`（含每一轮检出项与返工动作）。

| 轮次 | 裁决 | 关键检出 |
| --- | --- | --- |
| 关卡 A（方案）· 第 1 轮 | **FAIL** | ① `set_tracing_disabled(True)` 会让本地 `TracingProcessor` 完全不回调 → trace 落盘不可达；② 浏览器原生 `EventSource` 只能 GET，与「POST /api/chat」不可兼得 |
| 关卡 A（方案）· 第 2 轮 | **PASS（附编码期必改提醒）** | 确认上述两条已修；另给出 9 条编码期提醒（`mes_agent` 未进 setuptools packages、`agent_test.py` 的 CI 收集风险、落盘设计三处表述不一致等），已全部落实 |
| 关卡 B（功能范围趟平） | — | 既有 `store.py` / `server.py` 位于**被调用的对侧**，本次只复用未修改，不构成「漏趟旧手搓」 |
| 关卡 C（交付前 diff 审计） | 见 `docs/05-Agent方案与交付.md` | — |

**核心原则的落地**：

| 能力 | 用什么 | 不用什么 |
| --- | --- | --- |
| Agent 循环 | `openai-agents` 0.30.0 官方 SDK | 不自写 agent loop |
| MCP 客户端 | `agents.mcp.MCPServerStdio` | 不手写 JSON-RPC |
| LLM 调用 | `openai` 3.76.1 官方 SDK | 不手写 HTTP / 重试 |
| 服务端 SSE | `sse-starlette` 5.0.0 | 不手写 SSE 帧格式 |
| 浏览器 SSE | vendor `@coderminer/fetch-event-source` 3.1.0 | 不手写帧切分 / 重连退避 |
| 工具白名单 | 官方 `ToolFilterStatic` | 不手写工具过滤 |
| run_id | 官方 `gen_trace_id()` | 不自己 uuid4 |
| span 采集 | 官方 `TracingProcessor` 子类 | 不改 SDK 内部 |
| markdown / 消毒 | vendor `marked` / `DOMPurify` | 不手写 markdown 解析器 |

**不新增写工具、不复制 `store.py` 的 SQL、不复述 DSN 与 SPARQL 端点、不在前端硬编码第 N 份工具清单**
—— 这四条是本次的硬边界。
