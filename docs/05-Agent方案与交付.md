# 方案：MES 本体 Agent（可观测前端）— 送审版

> 送审对象：反手搓纯净计划审计员（关卡 A）
> 关联需求：用户要求「搭建一个自己的 agent，可视化前端页面，运行状态与工具调用可观测」，
> 且「所有操作和实现都必须基于『ontology 本体建模 → 存储到 PostgreSQL → 帮助 agent 理解自然语言』这一步的基础上」。

---

## 0. 范围

**本步交付**

1. 一个基于 DeepSeek 的 MES 本体问答 Agent（本地跑，127.0.0.1:8000）。
2. 可视化前端页面：对话 + **实时运行状态** + **工具调用时间线**（可展开看入参/出参/耗时）。
3. 运行留痕：每次运行的 trace 落盘为 JSON，可回看。
4. 交付使用文档 + 反手搓审计报告。

**本步不做**

- 不改本体 TTL、不改 `mes_ontology/` 的**任何逻辑**（仅修正 `server.py` 一处过时的注释，见 §6）。
- 不做 RAG / 向量检索、不做数据权限（ABAC/RBAC）、不做本体编辑（工具只读）。
- 不上公网、不部署到任何公共 URL。
- 不新增依赖到 `pyproject.toml` 的 `dependencies`（只加 `agent` extra，见 §3）。

---

## 1. 架构：Agent 建立在既有本体层之上

**关键约束（用户明确要求）**：Agent 必须建立在「本体已建模并灌进 PostgreSQL」这一步的基础上。

本仓库的既有链路已经完整具备该基础：

```
ontology/mes-battery.ttl   ← 本体模型（38 类 / 47 属性 / 86 实例）
        │  loader.py（SHACL 校验 → 建表 → 授权 → 幂等写入）
        ▼
PostgreSQL 16 (triples 表)  ← 物化视图
        ▲
        │  store.py（SQL 通路 + Ontop SPARQL 通路，同一份数据不复制）
mes_ontology/server.py      ← MCP 收口 Server：9 个只读工具
        │  stdio
        ▼
★ 本步新增：MES 本体 Agent（DeepSeek 驱动）★  ← 本次交付
```

**Agent 不自己写 SQL、不自己解析 TTL、不自己连 PG**。它通过既有 MCP Server 的 9 个只读工具
访问本体数据。这既是用户「基于这一步」要求的直接落实，也避免了同一套本体查询被写两遍
（`store.py` 是唯一 SQL 来源）。

**新增运行期拓扑**

```
浏览器 (前端页面)
   │  POST /api/chat  →  SSE (text/event-stream) 实时推送运行状态与工具调用
   ▼
Starlette 应用 (mes_agent/app.py)
   │  ├─ openai-agents Runner.run_streamed()  ← Agent 循环（官方 SDK）
   │  ├─ MCPServerStdio → 拉起 mes_ontology.server 子进程 → 9 个只读工具
   │  └─ 事件总线 → SSE + JSON trace 落盘
   ▼
DeepSeek API (deepseek-flash, /v1/chat/completions, OpenAI 兼容)
```

---

## 2. 官方原生能力与既有手搓排查表（Gate A 强制项）

| 能力 | 采用的官方/成熟方案（含实测版本） | 本次功能直接路径上是否已有旧手搓 | 处置 |
| --- | --- | --- | --- |
| **Agent 循环**（模型↔工具往返、并行工具调用、终止条件） | `openai-agents` **0.30.0**（OpenAI 官方 Agents SDK）：`Runner.run_streamed()` | 无 | 采用官方 SDK，**不自写** agent loop |
| **MCP 客户端**（stdio 握手、list_tools、call_tool） | `agents.mcp.MCPServerStdio`（SDK 内置，底层用 `mcp` 2.4.1 客户端） | 无 | 采用官方封装，**不手搓 JSON-RPC** |
| **MCP 服务端**（9 个只读工具） | 既有 `mes_ontology/server.py`（本仓库已有） | 有，但**不在本次功能直接路径上要改**——本次只作为**被调用方**复用 | **原样复用，零改动**（见 §6） |
| **本体数据查询**（SQL/SPARQL） | 既有 `mes_ontology/store.py`（唯一 SQL 来源，已参数化 + 只读角色 + 超时 watchdog） | 有 | **原样复用，零改动**（见 §6） |
| **LLM HTTP 客户端** | `openai` **3.76.1** 官方 SDK（DeepSeek 为 OpenAI 兼容端点） | 无 | 采用官方 SDK，**不手搓 HTTP/重试** |
| **SSE 推送（服务端）** | `sse-starlette` **5.0.0**：`EventSourceResponse`（Starlette 官方生态） | 无 | 采用官方组件，**不手写 SSE 帧格式** |
| **Web 服务器** | `starlette` **1.11.2** + `uvicorn` **0.58.0** | 无 | 采用官方组件 |
| **SSE 客户端（浏览器端）** | `@coderminer/fetch-event-source` **3.1.0**（MIT，微软 `@microsoft/fetch-event-source` 的维护分支）**vendor 到本地 `web/vendor/`** | 无 | 采用成熟库，**不手写 SSE 帧切分 / 重连退避**（见 §2.1 B2 修复） |
| **Trace 落盘** | 事件序列 → 本项目 `TraceWriter` 写 JSON；SDK span → 官方 `TracingProcessor` 子类收集 | 无 | 官方 hook 收 span，JSON 落盘格式是领域特定的（见 §5.2） |
| **前端状态管理** | `fetch-event-source` 的 `onmessage` 回调 + 原生 DOM | 无 | 无框架依赖；仓库既有 `web/view.html` 也是原生 JS 风格，保持一致 |
| **工具白名单** | `agents.mcp.util.ToolFilterStatic`（SDK 官方静态过滤器） | 无 | 用官方能力收口，**不手写工具过滤**（见 §2.2） |
| **run_id 生成** | `agents.tracing.util.gen_trace_id()` | 无 | 用官方生成器，不自己 uuid4 |
| **MCP 属性命名** | mcp 2.4.1 为 **snake_case**（`server_info` / `input_schema` / `is_error` / `structured_content`），非 1.x 的 camelCase | 无 | 按实测取值，不凭记忆 |
| **工具调用配对** | `tool_call_item.raw_item.call_id` ↔ `tool_call_output_item.raw_item["call_id"]` | 无 | 实测确认，见 §4 #11 |
| **模型选择** | 用户已确认 `deepseek-flash` | 无 | 见 §5 |

### 2.1 关卡 A 首轮 FAIL 的两处阻断项与修复（**本版已修正**）

> 首轮裁决 `FAIL`，检出 2 条「外部 SDK / 协议行为与方案描述不符」红线。本版逐条修复并**重新实测**。

#### B1【红】`set_tracing_disabled(True)` 与本地 `TracingProcessor` 落盘互斥 → 改用 `set_trace_processors()` 替换

**首轮方案的错误**：以为「关掉 tracing」能顺带关掉上报 OpenAI 后端的 401，同时保留本地 processor 落盘。
**实测反证**（`agents/tracing/provider.py:548/578`）：tracing 被禁用时 `create_trace/create_span` 直接返回
`NoOpTrace` / `NoOpSpan`，**processor 永不回调** → §8 #4「trace 落盘」不可达，`mes_agent/traces.py` 成死代码。

**本版修复**：用 SDK 官方的**替换**语义 `set_trace_processors([LocalJsonProcessor()])`
（`agents/tracing/__init__.py:103`）——它把默认的 OpenAI 后端 exporter（**401 的真正来源**）整体换掉，
tracing 保持开启，本地 processor 正常收到回调。

**本轮实测证据**（`.probe/verify_fixes.py`，真实调用 DeepSeek）：

```
processor callbacks: ['on_trace_start', 'on_span_start', 'on_span_start', 'on_span_start',
                      'on_span_start', 'on_span_end:GenerationSpanData', 'on_span_end:TurnSpanData',
                      'on_span_end:AgentSpanData', 'on_span_end:TaskSpanData', 'on_trace_end']
on_span_end fired: True
final_output: 你好
```

> 注意：首轮方案用的 `add_trace_processor()` 是**追加**语义，默认 exporter 仍在列表里 → 401 依旧。
> 必须用 `set_trace_processors()`（替换）或 `remove_trace_processor()`。

#### B2【红】浏览器原生 `EventSource` 只能 GET，与「POST /api/chat」不可兼得 → vendor 成熟 SSE 客户端库

**首轮方案的错误**：同时声称「POST /api/chat → SSE」与「前端用原生 `EventSource`」。
**实测反证**：WHATWG/MDN 明确规定原生 `EventSource` **只能发 GET**，不能带 request body、不能自定义 header。
两条路径必有其一为假：
- 坚持原生 `EventSource` → 必须改成 GET + 服务端会话存储 → 新增一层自写状态机；
- 坚持 POST → 前端必须 `fetch()` + 手写 SSE 帧切分（`event:`/`data:` 前缀、多行拼接、半帧缓冲）
  + 手写重连退避 → 命中「手搓」红线。

**本版修复**：vendor `@coderminer/fetch-event-source` **3.1.0**（MIT，微软官方库的维护分支）到
`web/vendor/fetch-event-source/`（含 `fetch-event-source.js`、`parse.js`、`LICENSE`）。
它原生支持 **POST + body + 自定义 header + SSE 帧解析 + 重连退避 + AbortSignal**，
因此**既保留 POST 语义，又不自写任何 SSE 解析与重连逻辑**。

**为什么 vendor 到本地而不是走 CDN**：仓库既有 `web/view.html` 的 README §8 已知限制 #7 已点明
「可视化依赖 cdnjs：CDN 不可达或 SRI 不匹配时页面空白」。本项目要求**本地可跑**，
故把库文件随仓库分发（MIT 许可，保留版权头与 `LICENSE`），避免引入新的外部可用性依赖。

> 上一版方案 §7 声称「不手写 SSE 帧格式」，前提是「前端用原生 EventSource」——该前提本身不成立，
> 所以该断言当时是空的。本版把前提换成一个**实测存在的成熟库**，断言才真正成立。

### 2.2 对话场景只暴露模板工具（官方 `ToolFilterStatic`）

首轮审计额外指出（**本轮已实测复现**）：`readonly_sql` / `sparql_query` 两个裸查询逃生舱一旦暴露给
LLM，模型会**自发**去用——实测跑「厂里有哪些设备？」时，模型连续自发调用了 `sparql_query` 两次。
而两路语义不等价：裸 SQL 查 `rdf:type = mes:Equipment` 得 **0 条**（Equipment 无直接实例），
Ontop 的 `entities_by_type` 得 **7 条**（含子类推理）→ 验收标准 §8 #3「与工具直查一致」会出现口径分歧。

**本版处置**：用 SDK 官方 `ToolFilterStatic(blocked_tool_names=[...])` 只向对话暴露模板工具，
两个逃生舱保留给人工排障（不进对话，也就不进 Agent 的工具面）。

> 工具数随版本变化：本节写作时是 9 个注册 → 7 个进对话面；
> 加入 bat2024 schema 语义组（5 个）后是 **14 个注册 → 12 个进对话面**（见 `docs/08`）。
> 下面的实测证据是当时（9→7）的留档。

**实测证据**（`.probe/verify_filter.py`）：

```
tools visible to agent (filtered): 7
  ['describe_entity','entities_by_type','find_entities','graph_view',
   'out_of_spec_params','schema_overview','trace_lot']
readonly_sql hidden: True    sparql_query hidden: True
```

**另**：`MCPServerStdio(use_structured_content=True)`（SDK 官方参数）启用后，工具结果直接给结构化
JSON，模型不再收到 `{'type':'text','text':'...'}` 的二次包装，也避免重复内容。

**确无现成替代方案、必须自写的部分**（全部为业务装配，无通用库可替代）：

| 自写项 | 为什么没有现成替代 |
| --- | --- |
| `mes_agent/agent.py`：把 DeepSeek + 既有 MCP Server 组装成 Agent | 领域特定，无通用实现；底层循环/工具调用全由官方 SDK 承担 |
| `mes_agent/events.py`：把 SDK 的 `stream_events()` 翻译成前端要的 SSE 事件模型 | 领域特定 |
| `mes_agent/traces.py`：`LocalSpanProcessor`（官方 `TracingProcessor` 子类）+ `TraceWriter`（写 JSON） | 官方给了抽象基类；span 的 JSON 组织格式是领域特定的 |
| `mes_agent/app.py`：路由装配 | 领域特定 |
| `web/agent.html` + `web/agent.js`：前端页面 | 领域特定；沿用仓库既有原生 JS 风格 |
| `web/theme.css`：从既有 `web/view.html` 抽出的共用主题变量 | 避免同一套调色板出现第二份（对齐仓库「SQL 只有一份，不会漂移」的 ethos） |

> 以上自写项**均不含**手搓轮询 / 手写锁 / 手搓正则解析 / 无界缓存 / 布尔状态树，
> 详见 §7 自查。

---

## 3. 依赖策略（实测结论）

**实测环境事实**（本次已真机验证，非记忆）：

- 官方 PyPI `pypi.org` **不可达**（超时）；镜像 `pypi.tuna.tsinghua.edu.cn` 可达。
- 但该镜像的 WAF **对 pip 的 User-Agent 返回 403**（pip 26.1.2 的 UA 带 JSON 后缀
  `pip/26.1.2 {"ci":null,...}`）。已用排除法逐头验证：同一 URL 用 urllib 默认 UA → 200，
  用 pip 完整 UA → 403；其余头（Accept / Accept-Encoding / Cache-Control / Connection）均无关。
  ⇒ **`pip install` 直接走镜像不可行**，这是环境限制，不是用法错误。
- 因此本次通过「解析索引 + 手动下载 wheel + `pip install --no-index --find-links`」安装。

**最终依赖增量**：

| 包 | 版本 | 用途 |
| --- | --- | --- |
| `openai` | 3.76.1 | DeepSeek chat/completions 客户端 |
| `openai-agents` | 0.30.0 | Agent 循环 + MCP 客户端封装 + tracing 扩展点 |
| `jiter` | 0.21.0 | openai 依赖（结构化输出加速） |
| `sniffio` | 1.3.1 | openai 依赖 |
| `certifi` `requests` `urllib3` `charset-normalizer` `websockets` `griffelib` | 最新稳定 | openai-agents 传递依赖 |

**复用既有已装包**（不重复安装）：`mcp` 2.4.1、`httpx2` 2.18.2、`anyio` 4.16.0、
`starlette` 1.11.2、`uvicorn` 0.58.0、`sse-starlette` 5.0.0、`pydantic` 2.14.4。

> 注：`openai-agents` 0.30.0 依赖的正是 `httpx2>=2.12.0`，与本仓库 `mcp` 2.4.1 **同一条 HTTP 栈**，
> 不存在 httpx/httpx2 双栈问题。

**`pyproject.toml` 改动**：`dependencies` **保持不变**（既有 CI `pip install -e . --no-deps` 语义不受影响）；
新增 `[project.optional-dependencies].agent` extra 声明 `openai` / `openai-agents` / `starlette` / `uvicorn` /
`sse-starlette`；并把 `mes_agent` 加入 `[tool.setuptools] packages`
（不加的话 editable 安装后仓库外 `import mes_agent` 会 ModuleNotFoundError —— 首轮审计员实测确认）。

---

## 4. 关键实测结论（决定实现细节，非推测）

| # | 实测结论 | 证据 |
| --- | --- | --- |
| 1 | 用户给的 `DEEPSEEK_API_KEY` 环境变量**无效**（401 `Your api key ... is invalid`） | 直连 `api.deepseek.com` 实测 |
| 2 | `AI_OPENAI_API_KEY` / `OPENAI_API_KEY` **有效**，指向 `api.deepseek.com` | 同上，返回 `pong` |
| 3 | ⇒ 密钥读取必须做**多环境变量回退**，且**绝不入库**（`.gitignore` 已覆盖 `.env`） | 既有 `.gitignore` |
| 4 | `deepseek-flash` 与 `deepseek-v4-pro` **都是推理模型**：先流式吐 `reasoning_content`，再吐 `content` | 原始 SSE 逐帧观察 |
| 5 | `max_tokens` 过小会**被 reasoning 吃光**导致正文为空（实测 `max_tokens=120` → 正文空；`1500` → 正文正常） | 实测对比 |
| 6 | `agents` SDK 默认模型是 `gpt-5.6-luna`，DeepSeek 会 400 报错 | 实测报错原文 |
| 7 | 官方 tracing 默认上报 OpenAI 托管后端，对 DeepSeek key 必然 401 | 实测 `[non-fatal] Tracing client error 401` |
| 8 | `MCPServerStdio` 必须先 `await connect()`，否则 `Server not initialized` | 实测报错原文 |
| 9 | **一个已连接的 MCP Server 可跨多次 run 复用**（实测连跑 3 次，第 3 次仍正常） | 实测：11.6s / 4.8s / 第 3 次成功 |
| 10 | mcp 2.4.1 属性是 **snake_case** | `AttributeError: 'Tool' object has no attribute 'inputSchema'` → 改为 `input_schema` 后通过 |
| 11 | 工具调用配对键：`tool_call_item.raw_item.call_id` ↔ `tool_call_output_item.raw_item["call_id"]`；`raw_item` 是 `ResponseFunctionToolCall`（**直接**带 `name`/`arguments`/`call_id`，**没有** `.function` 子对象） | 实测打印，见 `.probe/verify_pairing.py` |
| 12 | `set_trace_processors([...])`（**替换**语义）既能去掉 OpenAI 后端 exporter（401 源），又能让本地 processor 收到回调；`set_tracing_disabled(True)` 会让 processor **完全不回调** | 实测对照，见 `.probe/verify_fixes.py` |
| 13 | `agents.tracing.util.gen_trace_id()` 生成 `trace_<32hex>`，可用作 run_id | 实测 |
| 14 | usage 取 `result.context_wrapper.usage`（`RunResultStreaming` **没有** `usage` 属性，直接访问会 AttributeError） | 实测 |
| 15 | `ToolFilterStatic(blocked_tool_names=[...])` 实测可把 9 个工具收到 7 个 | 实测，见 §2.2 |
| 16 | 浏览器原生 `EventSource` **只能 GET**（不能带 body/自定义 header） | WHATWG/MDN；这正是 B2 的成因 |
| 17 | `use_structured_content=True` 后工具结果为结构化 JSON，不带 `{'type':'text'...}` 包装 | 实测 |

---

## 5. 实现设计

### 5.1 目录（新增）

```
mes_agent/__init__.py
mes_agent/config.py        环境变量与密钥回退、模型/端点/端口配置
mes_agent/agent.py         组装 Agent（DeepSeek + MCPServerStdio）+ 事件翻译
mes_agent/events.py        SSE 事件模型（run_start/reasoning/message_delta/tool_call/tool_result/usage/run_end/error）
mes_agent/traces.py        TracingProcessor 子类（span 收集）+ JSON trace 落盘
mes_agent/app.py           Starlette 应用：路由 + SSE + 静态页
web/agent.html             前端页面（对话 + 运行状态 + 工具调用时间线）
web/agent.js               前端逻辑（fetch-event-source + marked + DOMPurify）
web/theme.css              与 web/view.html 共用的深色主题变量
web/vendor/fetch-event-source/  vendor 的 SSE 客户端（MIT，@coderminer/fetch-event-source 3.1.0）
web/vendor/marked/               vendor 的 markdown 渲染器（MIT，marked 18.4.4）
web/vendor/dompurify/            vendor 的 HTML 消毒器（MPL-2.0 OR Apache-2.0，DOMPurify 3.5.2）
tests/agent_test.py        Agent 端到端测试（A0–A5，无密钥时 SKIP）
docs/05-Agent方案与交付.md   交付使用文档
```

> **vendor 目录说明**（首轮审计要求披露）：
> 三个库都是**上游原版**随仓库分发，不是手写伪装 ——
> `fetch-event-source/parse.js` 与 `LICENSE` 与 npm tarball **逐字节一致**，
> `fetch-event-source.js` 仅差 **1 行**：`from './parse'` → `from './parse.js'`
> （浏览器原生 ESM 相对说明符必须带扩展名，否则页面白屏）。
> **重新 vendor 时务必保留这一行修正**，否则模块加载会静默失败。
> `package.json` 是手写的存根（仅记 name/version/license/repository），非上游文件。

### 5.2 可观测性设计（用户核心诉求）

**实时（SSE）**——前端逐条渲染：

| 事件 | 含义 |
| --- | --- |
| `run_start` | 本轮开始（run_id、模型、问题） |
| `reasoning` | 推理增量（DeepSeek 的 `reasoning_content`） |
| `message_delta` | 正文增量 |
| `tool_call` | **工具调用开始**：工具名 + 入参 + `call_id` |
| `tool_result` | **工具调用结束**：出参摘要 + 耗时 ms + 是否出错（按 `call_id` 配对，见 §4 #11） |
| `usage` | token 用量（prompt/completion/total，取 `result.context_wrapper.usage`，见 §4 #14） |
| `run_end` | 本轮结束（状态 + 耗时 + 总工具调用数） |
| `error` | 异常 |

**落盘（留痕）**——`traces/<run_id>.json`，含完整事件序列、工具入参/出参、耗时、usage。

实现路径：`Runner.run_streamed()` → `stream_events()` → 翻译为上述事件 →
(a) `EventSourceResponse` 推给浏览器；(b) 同步追加进本次 run 的事件缓冲；
run 结束时把事件缓冲 + SDK span 摘要一起写成 `traces/<run_id>.json`。

> **修正说明**：上一版写「落盘由 `TracingProcessor.on_span_end` 负责」是**错的**（见 §2.1 B1）。
> 本版改为：**事件翻译器同时负责 SSE 推送与事件缓冲落盘**——翻译器本来就握有全量事件，
> 再引一条 tracing hook 只会造成「两份事实来源」。SDK 的 tracing span 仍保留
> （用 `set_trace_processors` 挂本地 processor），作为**补充**的 span 级细节写入同一份 JSON。

### 5.3 关键实现约束

- **密钥**：`config.py` 按 `DEEPSEEK_API_KEY` → `AI_OPENAI_API_KEY` → `OPENAI_API_KEY` 顺序回退，
  全部缺失时**启动即报错并给出可操作提示**（不静默降级）。
  **注意**：用户环境里的 `DEEPSEEK_API_KEY` 本身无效（§4 #1），有效的是 `AI_OPENAI_API_KEY`，
  所以回退链是**功能性必需**，不是防御性冗余。
- **模型**：默认 `deepseek-flash`（用户已选），经 `AGENT_MODEL` 可覆盖。
- **`max_tokens`**：默认 4096（实测必须留足 reasoning 预算，见 §4 #5）。
- **MCP 连接**：应用 lifespan 内 `connect()` 一次，跨请求复用（实测可行，§4 #9）；
  关闭时 `cleanup()`。
- **tracing**：`set_trace_processors([LocalJsonProcessor()])`——**替换**默认的 OpenAI 后端 exporter
  （401 的真正来源），保留 tracing 开启（§2.1 B1）。**不得**再用 `set_tracing_disabled(True)`。
- **工具白名单**：`ToolFilterStatic(blocked_tool_names=["readonly_sql","sparql_query"])`（§2.2）。
- **结构化输出**：`MCPServerStdio(use_structured_content=True)`。
- **DSN 不复述**：`config.py` **不复述** `store.DEFAULT_DSN` / `store.SPARQL_ENDPOINT`；
  MCP 子进程的 env 传 `**os.environ`，让 `store.py` 自己解析默认值（唯一事实来源）。
- **run_id**：`agents.tracing.util.gen_trace_id()`，不自己 uuid4。
- **只读边界**：Agent 只能通过既有只读工具访问数据，**不新增任何写工具**。
- **本地绑定**：只监听 `127.0.0.1`，不监听 `0.0.0.0`（用户选择仅本地）。

### 5.4 前端页面

沿用仓库 `web/view.html` 的原生 JS + 深色主题风格，三个区域：

1. **对话区**：提问输入 + 回答（流式渲染）。
2. **运行状态面板**：当前状态（推理中 / 调用工具 / 生成中 / 已完成）、
   已调用工具计数、累计耗时、token 用量。
3. **工具调用时间线**：每次调用一条，可展开看工具名 / 入参 / 出参 / 耗时 / 错误标记。

**主题复用**：把既有 `web/view.html:8-16` 的深色变量抽到 `web/theme.css`，
两个页面共用同一份，避免同一套调色板出现第二份（对齐仓库「SQL 只有一份，不会漂移」的 ethos）。

**SSE 客户端**：vendor 的 `@coderminer/fetch-event-source`（§2.1 B2），
用法为 `fetchEventSource(url, { method: 'POST', body, headers, signal, onmessage })`。
POST 语义保留（问题在 body 里，不进 URL、不进日志），断线重连与 SSE 帧解析由该库负责。

---

## 6. Gate B 论证：本次功能直接路径上的旧手搓处置

**判据**：只连坐「直接支撑本次功能」的旧手搓；与本次功能无关的跨模块历史代码自动跳过。
**口径澄清**（首轮审计员已裁定本论证成立，此处补齐边界）：
「本次功能直接路径」= **本次必须新写的代码**；旧手搓若在**被调用的对侧**（经协议消费、不共享实现层），
则「复用而不修改」不构成「漏趟旧手搓」。

| 触达路径 | 是否存在旧手搓 | 处置 |
| --- | --- | --- |
| Agent 循环 | 无（本次新建，用官方 SDK） | — |
| MCP 客户端 | 无 | — |
| LLM 调用 | 无 | — |
| SSE / Web | 无 | — |
| `mes_ontology/server.py` | 是，但本次**只作为被调用方**，不修改 | **零改动**。它是「收口接口」，设计上就该被复用；若在本次把它拆了重写，反而破坏 §1 的复用前提 |
| `mes_ontology/store.py` | 是，本次**不修改** | **零改动**。它是唯一 SQL 来源，Agent 不重复实现查询 |

**结论**：本次功能直接路径上**不存在需要趟平的旧手搓**——旧手搓（`store.py` 的 SQL /
`server.py` 的 MCP 封装）都在**被复用的对侧**，本次工作不与之重叠，不存在"顺着旧手搓再叠补丁"。

**边界（本次必须遵守）**：新代码**不得**复刻 `store.py` 的 SQL / 谓词常量 / DSN 默认值
（`config.py` 不复述 `DEFAULT_DSN` 与 `SPARQL_ENDPOINT`），也**不得**在前端硬编码第 4 份工具清单
（工具名与描述的唯一来源是 `server.py` 的装饰器常量，经 `list_tools` 运行时下发）。

**旁带修正（首轮审计员指出）**：`mes_ontology/server.py:1` 的模块 docstring
写「7 个只读工具」，实际是 9 个。本次同步修正为 9。

> **修正理由（按首轮审计员意见更正）**：模块 docstring **不是**「Agent 看到的工具说明面」——
> MCP 下发的是各 `@server.tool(description=...)`，模块 docstring 从不下发给客户端。
> 所以这条修正的价值是**消除代码里的错误信息**（维护性），与「模型被误导」无关。
> 改动仅限注释行，**不触碰任何逻辑**。

---

## 7. 自查：命中《手搓实锤清单》的项

| 清单项 | 本方案 | 说明 |
| --- | --- | --- |
| 散落布尔标志 + 深层 if/else 硬拼状态流转 | **无** | Agent 状态由 SDK 的 `stream_events()` 事件类型驱动，前端按事件类型分派，不维护布尔树 |
| 手写 for/while 轮询 / setTimeout 猜任务完成 / 手写 Promise 锁 | **无** | SSE 由 `sse-starlette` 推送；前端用 `fetch-event-source`（成熟库），**不轮询、不手写重连退避** |
| 手写目录递归 / CLI 参数手切 / 正则解析 YAML/TOML/JSON | **无** | 配置用环境变量；JSON 用 `json` 标准库；**不引入 TOML/YAML 解析** |
| 复制粘贴同源正则 / 多份相同工具函数 / 裸 catch{} | **无** | 工具清单**从 MCP 动态发现**（`list_tools`），不硬编码 9 个工具名；白名单用官方 `ToolFilterStatic` |
| 无界全局 Map/Set 缓存 | **无** | trace 落盘后不在内存留全集；仅保留**当前请求**的在途状态 |
| 会跳变的文本混入底层缓存键 / 顶层 System Prompt | **无** | 不自建缓存键；System Prompt 是**固定**文案，不含 run_id / 时间戳 |
| 向 userPrompt 硬拼私有协议前缀 | **无** | userPrompt 就是用户原话 |
| 只读检查脚本偷偷写盘 | **无**（已修正措辞） | 首轮审计员指出 `.probe/probe_agent_libs.py` 会把 wheel 写到 `.probe/wheels/`——那是**依赖安装探针**，不是审计门禁；`.probe/` 已加入 `.gitignore`。trace 落盘是**产品功能本身**，非门禁副作用 |

> **首轮审计员的批评已接受**：上一版 §7 声称「不手写 SSE 帧格式」，但其前提「前端用原生 EventSource」
> 本身不成立（原生 EventSource 只能 GET），所以该断言当时是**空的**。本版把前提换成
> **实测存在的成熟库**（`fetch-event-source`），该断言才真正成立。

---

## 8. 验收标准

1. `python -m mes_agent.app` 启动后，`http://127.0.0.1:8000/` 返回前端页面。
2. 页面提问「厂里有哪些设备？」→ 能看到：推理流、**≥1 条工具调用记录**（工具名+入参+出参+耗时）、最终答案。
3. 答案内容与既有 MCP 工具直查结果一致（7 台设备），证明确实走了本体数据而非编造。
4. 运行结束后 `traces/<run_id>.json` 存在，含完整事件序列。
5. 工具调用时间线可展开显示完整入参/出参 JSON。
6. 密钥不出现在仓库任何文件中（`git grep` 验证）。
7. **前端 POST 语义成立**：问题走 request body，不出现在 URL 与服务端访问日志里。
8. **对话面只暴露 7 个模板工具**：`readonly_sql` / `sparql_query` 不出现在 Agent 的工具清单里。
9. 既有测试不回归：`tests/smoke_test.py` 等全部仍通过。

> ⚠️ **基线说明（首轮审计员指出）**：工作区存在**本次之前**的未提交改写，**与本方案无关**：
>
> | 文件 | 状态 | 对 CI 的影响 |
> | --- | --- | --- |
> | `ontology/mes-battery.ttl` | 改写为 898 三元组（库内与既有测试断言为 810） | 若入库，既有 `smoke_test` / `stdio_test` / `loader_test` 的 810 断言会红；Ontop 映射同步校验也会红 |
> | `tests/test_ontology.py` | 未跟踪的模块级临时脚本，硬编码 `D:\desk\study\work\test\...` 绝对路径 | 若入库，pytest 在 ubuntu CI 上收集期即抛错（collection error） |
>
> 本次**不提交**这两个文件（它们不属于本方案的产出，且入库会让 CI 必红），
> 也不在漂移基线上判定既有测试 —— 验收第 3/9 条在**一致基线**（库内现状 810）上判定。
> 这两件事是否入库由用户另行决定。
>
> **后续处置结果（见 `docs/07-本体落库与自然语言转换.md`）**：
> `ontology/mes-battery.ttl` 的改写经核查是**正确的 OWL 建模修正**（86 个个体补 `owl:NamedIndividual`，
> 810 基线里 0 个声明），已连同「检验标准 / 单件级检验项」建模一并入库，并把全部断言重基线到 **1073 三元组**；
> `tests/test_ontology.py` 也已**改造成可移植的断言式测试 `tests/ontology_test.py`（T18）入库**
> （路径由仓库根推导 + `__main__` 守卫 + 接入 `tests/test_suite.py` 跑在 CI 里），
> 探索用的打印脚本保留在 `tools/ontology_probe.py`。

---

## 9. 风险与缓解

| 风险 | 缓解 |
| --- | --- |
| 镜像 WAF 拦 pip | 已用离线 wheel 安装路径解决；`docs` 记录完整步骤 |
| `DEEPSEEK_API_KEY` 无效 | 多环境变量回退 + 启动时明确报错 |
| reasoning 吃光 token 预算 | `max_tokens` 默认 4096，实测 1500 已足够 |
| SDK 默认模型是 OpenAI 的 | Agent 显式指定 `deepseek-flash` |
| SDK 默认 tracing 上报 OpenAI 后端 401 | `set_trace_processors([...])` **替换**默认 exporter（**不是** `set_tracing_disabled`） |
| MCP 子进程泄漏 | lifespan 内统一 `cleanup()` |
| 前端 SSE 客户端随仓库分发 | MIT 许可，保留版权头 + `LICENSE`；本地分发避免 CDN 不可达风险 |
| 浏览器原生 `EventSource` 只能 GET | 用 `fetch-event-source`（POST + body），见 §2.1 B2 |
