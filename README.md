# 本体数据接入 Agent 的收口接口（初版 demo）

### 对话选库

网页默认选择 **bat2024 本体**。在输入框左侧切换到 **MES 演示** 可查询演示批次。
两边分别显示本页对话记录，每次请求只提交当前问题。服务端按库限制模型工具，查询失败不会跨库重试。
此处隔离的是问答范围，两个库仍共用只读账号，不提供用户级授权。

- 选择 bat2024 试问「武汉1工厂有哪些车间？」或「BAT_WIP_ORDER 有哪些字段？」。
- 查询实例可调用 `schema_search(keyword="", kind="individual")`。当前快照含 10 个命名个体，无生产流水。
- 选择 MES 演示试问「CELL-LOT-2612-A02 的上游批次有哪些？」。
- `POST /api/chat` 示例为 `{"source":"bat2024","question":"正极1号线的编码是什么？"}`。
  API 省略 source 时兼容旧客户端，固定使用 mes。仅接受 mes 和 bat2024。
  `GET /api/tools?source=bat2024` 可查看本轮工具范围。


把本体数据（TTL）灌进 PostgreSQL，用一个 **MCP Server（stdio，14 个只读工具）** 作为 Agent 访问本体的**收口接口**，配一份测试本体和一张轻量关系图。你在 VSCode / PyCharm 里直接测。

- 测试数据：MES 新能源电池测试本体（`ontology/mes-battery.ttl`，40 类 / 53 属性 / 106 实例 / 1073 三元组，SHACL 合规）
- 第二个数据源：bat2024 关系库 schema 本体（`ontology/bat2024-ontology.ttl`，446,464 三元组 / 1,766 类 / 5,385 外键关系，**独立库**，见 §1.1）
- 后续换成公司本体知识库：换 TTL 重灌即可，接口不变（见 §9）

> 设计依据与取舍见 `docs/03-方案-PG收口版.md`；可行性与商用结论见 `docs/02-架构评审-可行性与商用.md`；
> 代码实现讲解见 `docs/04-代码实现讲解.md`。

> ## ★ MES 本体 Agent（DeepSeek 驱动 + 可观测前端）
>
> 在上面的收口接口之上，**已有一个可运行的本体问答 Agent**：本地起一个服务、浏览器提问、
> 实时看运行状态与每一次工具调用（工具名 / 入参 / 出参 / 耗时），运行留痕落盘为 JSON。
>
> ```powershell
> docker compose up -d
> .\.venv\Scripts\python.exe -m mes_ontology.loader     # 灌库
> .\.venv\Scripts\python.exe -m pip install -e .[agent]   # Agent 依赖
> $env:AI_OPENAI_API_KEY = 'sk-...'                      # 密钥只从环境变量读
> .\.venv\Scripts\python.exe -m mes_agent.app            # → http://127.0.0.1:8000/
> ```
>
> Agent **不自己写 SQL、不自己解析 TTL**：它经由上面那 14 个只读 MCP 工具访问本体数据，
> 因此"本体建模 → PostgreSQL → 自然语言转换"这条链是唯一事实来源。
>
> - 使用文档：`docs/06-Agent交付使用文档.md`
> - 方案 + 反手搓审计全记录：`docs/05-Agent方案与交付.md`
> - 本体落库到 PG + 自然语言转换落地（含「为何不加 Apache AGE」的论证）：`docs/07-本体落库与自然语言转换.md`
> - bat2024 关系库 schema 本体接入（数据库隔离）：`docs/08-bat2024-schema本体接入.md`

---

## 1. 数据层：两条通路，同一份数据

```
                       ┌──────────────────────────────────────────┐
   Agent ──MCP(stdio)─┤ mes_ontology/server.py  14 个只读工具      │
                       └───┬──────────────────────────┬───────────┘
                           │ SQL 通路                │ SPARQL 通路
                           ▼                        ▼
                   PostgreSQL 16            Ontop 5.5.0 (OBDA)
                   triples 表 1073 行       /sparql 端点
                           ▲                        │
                           └──── 只读执行 ──────────┘
                            数据不复制、不落 RDF 副本
```

### 1.1 两个物理隔离的数据源

| 数据源 | 库 | 语义 | 工具 | 规模 |
| --- | --- | --- | --- | --- |
| `mes` | `ontology` | 业务语义（批次 / 工单 / 工艺参数 / 检验项） | `schema_overview` `find_entities` `describe_entity` `trace_lot` `out_of_spec_params` `graph_view` `readonly_sql` `sparql_query` `entities_by_type` | 1,073 三元组 / 40 类 |
| `bat2024` | `ontology_bat2024` | 表 / 列 / 外键与命名个体 | `schema_stats` `schema_search` `schema_class_detail` `schema_property_detail` `schema_table_map` | 446,464 三元组 / 1,766 类 |

**隔离是物理的，不是约定**：两个 PostgreSQL 库、两套只读授权、两套 DSN 环境变量
（`MES_DSN` / `BAT2024_DSN`）、两个命名空间（`http://example.org/mes-battery#` /
`urn:bat2024:onto:`）。网页每轮显式发送 `source`，未注册的数据源直接报错。

为什么不合并到一张表：bat2024 有 1,766 类 / 52,487 数据属性，
`schema_overview` 会变成 1,800+ 类，既撑爆 LLM 上下文，也会让既有断言与 CI 全崩。

灌第二个库：

```powershell
# 建库（空卷首次初始化时 docker/init/02-bat2024-db.sql 自动完成；已有卷手动补建）
docker exec mes-ontology-pg psql -U postgres -d postgres -c "CREATE DATABASE ontology_bat2024;"
# 灌数据（这份本体没有 SHACL 形状文件，所以 --no-validate）
.\.venv\Scripts\python.exe -m mes_ontology.loader `
    --ttl ontology\bat2024-ontology.ttl `
    --dsn "host=127.0.0.1 port=5434 dbname=ontology_bat2024 user=postgres password=mes-demo" `
    --no-validate
```

汇报用统计：`.\.venv\Scripts\python.exe tools\bat2024_report.py --out docs\bat2024-schema-report.md`


| 通路 | 工具 | 特点 |
| --- | --- | --- |
| **SQL 通路** | `schema_overview` `find_entities` `describe_entity` `trace_lot` `out_of_spec_params` `graph_view` `readonly_sql` | 快、精确、已压测。缺点：谓词是**手写常量**，查「所有设备」得自己拼 `Coater or Roller or ...` |
| **SPARQL 通路** | `sparql_query` `entities_by_type` | 用**本体词汇**查询，Ontop 做**子类推理**：`?x a mes:Equipment` 直接返回 7 个设备实例 |

两条通路读的是同一份 PG 数据。Ontop 是 `docs/02` 里推荐的生产化路径，本步把它作为**可选端点**接进来了。

---

## 2. 快速开始

```powershell
# 1) 起整套容器（compose 项目名 mes-ontology，Docker Desktop 里是一个组）
docker compose up -d

# 2) 灌库（SHACL 校验 → 建表 → 显式授权 → 幂等写入）
.\.venv\Scripts\python.exe -m mes_ontology.loader

# 3) 导出关系图数据（可选）
.\.venv\Scripts\python.exe -m mes_ontology.export_graph --identifier CELL-LOT-2612-A02 --depth 2

# 4) 跑测试
.\.venv\Scripts\python.exe tests\smoke_test.py     # T0–T9 + T11/T13/T14/T16/T17
.\.venv\Scripts\python.exe tests\stdio_test.py     # 真实 stdio 子进程握手
.\.venv\Scripts\python.exe tests\loader_test.py    # T10 幂等 + T12 保真（会重灌数据）
```

### 依赖

```powershell
.\.venv\Scripts\python.exe -m pip install --index-url https://pypi.org/simple mcp "psycopg[binary]" rdflib pyshacl setuptools
.\.venv\Scripts\python.exe -m pip install -e . --no-deps     # 让 mes_ontology 从任意工作目录可导入
```

> **为什么要 `pip install -e .`**：客户端是用 `python -m mes_ontology.server` 拉起子进程的，
> 而 `-m` 依赖「当前工作目录恰好是项目根」。装成 editable 包后，任何 cwd 都能起。

---

## 3. 在客户端里怎么用（**别在 IDE 的「运行」窗口里直接跑 `server.py`**）

stdio MCP Server 的工作方式是：**客户端自己拉起子进程**，通过它的 stdin/stdout 收发 JSON-RPC。所以：

- 在 PyCharm / VSCode 的「运行」窗口直接 Run `server.py` → 进程起来后就在等 stdin，
  **控制台空白、一直挂着，这是正常的，不是报错**。那个进程没有任何客户端连接，谁也调不到它的工具。
- 正确做法：让**客户端**去拉起它。VSCode 已配好 `.vscode/mcp.json`：
  命令面板 **MCP: List Servers → mes-ontology → Start**，然后在 Copilot Chat 的 Agent 模式下就能看到 14 个工具。

**PyCharm** 里同理：在 PyCharm 的 MCP 客户端配置里（AI Assistant / Junie 的 MCP 设置）填一个 stdio server：

| 字段 | 值 |
| --- | --- |
| 命令 | `D:\desk\study\work\test\.venv\Scripts\python.exe` |
| 参数 | `-m` `mes_ontology.server` |
| 工作目录 | `D:\desk\study\work\test` |
| 环境变量 | `MES_DSN=host=127.0.0.1 port=5434 dbname=ontology user=ontology_ro password=ro-demo` |

**排查口诀**：

- 报 `ModuleNotFoundError: No module named 'mes_ontology'` → 没装 editable 包（见 §2）。
- 面板里出现 `my-mcp-server-xxxx` 之类的条目并显示「错误 | 启动」→ 那是 VSCode「添加 MCP 服务器」
  向导生成的**桩配置**（`python server.py`，项目根没有 `server.py`），删掉即可。
- 两条都报「错误 | 启动」且配置内容没问题 → 先确认**工作区已被信任**（VSCode 在未信任的工作区里
  会禁用 MCP 服务器），再看命令面板 **MCP: Show Output** 里的具体报错。
- 客户端连不上但没有任何报错 → 多半是自己在 IDE 里手动跑了一个多余的实例。

---

## 4. 九个只读工具

| 工具 | 作用 |
| --- | --- |
| `schema_overview()` | 全部类（中文标签、父子关系）与属性（定义域/值域）——让 Agent 先看词表再提问 |
| `find_entities(keyword, limit=50)` | 按名称/编码/批次号模糊定位 |
| `describe_entity(identifier)` | 单个实体的全部属性 + 出边/入边邻居 |
| `trace_lot(lot_code, direction)` | 批次追溯（见下） |
| `out_of_spec_params(work_order=None)` | 工艺参数超差检出，可按工单 IRI 或编码过滤 |
| `graph_view(identifier, depth=2)` | 关系图 `{nodes, edges, truncated}`，depth 0–3 |
| `readonly_sql(sql)` | 只读 SQL 逃生舱 |
| **`sparql_query(sparql)`** | **只读 SPARQL 逃生舱**（只放行 SELECT/ASK），走 Ontop |
| **`entities_by_type(type_iri, limit=50)`** | **按类查实例，自动含子类实例**（Ontop 推理） |

### `trace_lot` 为什么要两路并集

- `derivedFromLot`：**批次自己声明**的来源；
- `consumesLot`：**工单实际消耗**的物料批次（经 `producesLot` 关联到产品批次）。

测试数据里故意留了不一致：`CELL-LOT-A02` 的 `derivedFromLot` 只有 4 个物料批次，
而其工单 `WO-2612-002` 的 `consumesLot` 有 6 个。**只走单路径会静默漏掉 `LOT-CUS-2612-01`。**
所以返回按批次聚合成一行，`paths` 数组标注来源路径，`distinct_lots` 给出并集规模。
两路都为空时 `note` 明确写「两路均无关联」，不返回空列表了事。
`lotNo` 若命中多个实体，返回 `ambiguous_lotNo` 错误而不是静默取第一条。

### 两条通路的差别（这才是 Ontop 的价值）

| 问题 | SQL 通路 | SPARQL 通路 |
| --- | --- | --- |
| 「所有设备有哪些」 | 得自己拼 7 个类的 `type` 条件 | `?s rdf:type mes:Equipment` → 直接 7 条 |
| 「涂布面密度超差了吗」 | JOIN value/lower/upper | `FILTER (?v < ?lo \|\| ?v > ?up)` |
| 「名称含『涂布』的」 | `ILIKE '%涂布%'` | `FILTER(CONTAINS(STR(?name),"涂布"))` |
| 数据来源 | PG `triples` 表 | **同一张** PG `triples` 表（Ontop 翻译成 SQL 下推） |

### 试几个问题

- 「`CELL-LOT-2612-A02` 的上游物料批次有哪些？」→ `trace_lot(forward)`，`distinct_lots=6`
- 「`LOT-CUS-2612-01` 被哪些产品批次用了？」→ `trace_lot(backward)`，只有 `consumesLot` 路径命中
- 「哪些工艺参数超差了？」→ `out_of_spec_params()`，涂布面密度 158.6 < 160、辊压厚度 0.112 > 0.110
- 「A02 的关系图」→ `graph_view(identifier="CELL-LOT-2612-A02", depth=2)` → 36 节点 / 66 边
- 「厂里有哪些设备？」→ `entities_by_type(type_iri="http://example.org/mes-battery#Equipment")` → 7 条（含子类）

---

## 5. 目录结构

```
compose.yaml                  compose 项目 mes-ontology：pg + pgadmin + ontop
docker/init/01-roles.sql      只读角色 + 默认权限 + REVOKE TEMP + 角色级超时
docker/init/02-bat2024-db.sql 第二个数据源的库（bat2024 schema 本体），同款只读授权
docker/pgadmin/servers.json   pgAdmin 预注册连接（host=pg）
docker/ontop/                 Ontop 配置与生成物（TBox + .obda 映射 + 踩坑记录）
docker/ontop/Dockerfile       Ontop 镜像构建：多阶段下载并校验 PostgreSQL JDBC 驱动
docker/ontop/.dockerignore    构建上下文只留 Dockerfile（本体/映射运行期挂载）
.github/workflows/ci.yml      GitHub Actions：compose 校验 + 映射同步校验 + pytest 集成
ontology/                     测试本体 TTL + SHACL shapes（mes-battery / bat2024）
mes_ontology/__init__.py
mes_ontology/store.py         共享查询模块：DDL、SQL、SPARQL、整形、超时封装、数据源注册表
mes_ontology/server.py        MCP 收口 Server（stdio，14 个同步工具）
mes_ontology/loader.py        TTL → PG：建表 → 显式授权 → 幂等写入
mes_ontology/export_graph.py  导出可视化 JSON / JS
web/view.html                 vis-network 页面
web/graph.json|js             导出的图数据（js 供 file:// 下 <script src> 加载）
tests/smoke_test.py           T0–T9 + T11/T13/T14/T16/T17
tests/stdio_test.py           真实 stdio 子进程握手
tests/loader_test.py          T10 幂等 + T12 保真
tests/ontology_test.py        T18 本体一致性（TTL 层，只读文件不连库）
tests/schema_test.py          S19 数据源隔离 + schema 本体形状（第二个库缺失时整体 SKIP）
tests/agent_test.py           Agent 端到端（真实 LLM + 真实 MCP）
tests/test_suite.py           pytest 包装层：把上面几个脚本当子进程跑（CI 用）
tools/ontology_probe.py       本体速查脚本：直接对 TTL 跑 SPARQL（不连库、不被 pytest 收集）
tools/bat2024_report.py       bat2024 schema 本体汇报统计（生成 docs/bat2024-schema-report.md）
.vscode/mcp.json              VSCode 接入配置
docs/                         方案、架构评审、代码实现讲解
```

`server.py` 与 `export_graph.py` **共用 `store.py`** —— SQL 只有一份，不会漂移。

---

## 6. 安全护栏

| 层 | 措施 | 说明 |
| --- | --- | --- |
| 持久数据写安全 | `ontology_ro` 只有 `SELECT`；`REVOKE TEMP ON DATABASE ontology FROM PUBLIC` | 结构性保证。T6 直接查权限位：TEMP / INSERT / UPDATE / DELETE / TRUNCATE 全 `false` |
| 只读事务 | 每条 SQL 查询先 `SET default_transaction_read_only = on` | 第二道写防护（第一道是角色权限） |
| 慢查询 | **每次查询新建同步连接 + `threading.Timer(timeout, conn.cancel)`** | 实测 `SELECT pg_sleep(5)` 在 3s 被取消；**`SET statement_timeout='0'` 前置也压得住** |
| SPARQL 只读 | `sparql_query` 只放行 **SELECT / ASK**（逐字符扫描，跳过 `<IRI>` 与字符串，避免 `#` 误判） | 写操作返回 `readonly_only` |
| SPARQL 超时 | HTTP 10 秒超时 + 返回行数上限 200 + `truncated` 标记 | — |
| 结果规模 | `fetchmany(n+1)` 探测 + `truncated` 标记 | 用户可见的 6 处截断点全部带标记 |
| 注入 | 6 个 SQL 模板工具全部用 psycopg 占位符参数化 | 逃生舱例外 |
| 授权时序 | init 的 `ALTER DEFAULT PRIVILEGES` + loader 建表后**显式** `GRANT SELECT ON triples` | 双保险 |

**为什么不用连接池**：定时器 `conn.cancel()` 与「连接归还池」存在跨线程竞态——查询已返回、连接已归还而
timer 尚未取消时，`cancel()` 会打断**另一个线程**的查询。每次查询新建连接（实测含建连共 0.017 s）竞态自然消失。

**为什么不用 `anyio.fail_after`**：mcp 2.4.1 用 `anyio.to_thread.run_sync` 执行同步工具，
工具线程内没有事件循环，实测抛 `NoEventLoopError`；Windows 上 psycopg 异步连接与 Proactor 事件循环也不兼容。

**授权时序**：`GRANT SELECT ON ALL TABLES` 只作用于**已存在**的对象，而 `triples` 由 loader **之后**创建，
空库 init 时命中 0 个对象 → 只读角色会 `permission denied`。所以 init 用
`ALTER DEFAULT PRIVILEGES FOR ROLE postgres`，loader 建表后再显式 `GRANT`（主路径）。

**逃生舱边界**：`readonly_sql` 按定义接收裸 SQL，不参数化、不写语句分类正则。
psycopg3 无参数时支持多语句，`SET` 也可执行——所以它**不承诺语句级限制**，
护栏只有三道：只读角色、`REVOKE TEMP`、定时器 watchdog。
多语句时返回**全部**结果集（`result_sets` 数组 + `result_set_count`）。

---

## 7. Docker Desktop 统一管理

compose 项目名 `mes-ontology`，Docker Desktop 里是一个组：

| 容器 | 端口 | 用途 |
| --- | --- | --- |
| `mes-ontology-pg` | `127.0.0.1:5434` | PostgreSQL 16（镜像固定 digest，命名卷） |
| `mes-ontology-pgadmin` | `127.0.0.1:5050` | 浏览器里查三元组表 / 核对权限 |
| `mes-ontology-ontop` | `127.0.0.1:8080` | SPARQL 1.1 端点（数据不复制，只翻译成 SQL 下推） |

pgAdmin 登录：`http://127.0.0.1:5050`，账号 `admin@example.com` / `admin-demo`，
连接已预注册（host = `pg`），首次连接密码手填 `mes-demo`。
Ontop 门户：`http://127.0.0.1:8080/`（官方 Web UI，可直接敲 SPARQL）。

**Ontop 镜像是本地构建的**（`mes-ontology/ontop:5.5.0`，不是直接拉官方镜像）：
官方 `ontop/ontop` 不带任何 JDBC 驱动，而它的 classpath 扫的是 `/opt/ontop/jdbc/*`。
`docker/ontop/Dockerfile` 用多阶段构建在**构建期**从 Maven Central 下载驱动并逐字节校验 sha256
后放进 `/opt/ontop/jdbc/`——仓库里不再存二进制。改了 Dockerfile 要重新构建：

```powershell
docker compose build ontop
docker compose up -d --force-recreate ontop
```

常用命令：

```powershell
docker compose ps          # 看三个容器状态
docker compose logs -f pg  # 看 PG 日志
docker compose down        # 停（保留数据卷）
docker compose down -v     # 停并删卷（会丢数据，需重新灌库）
```

**MCP Server 不在容器里**：它是 stdio 进程，由客户端拉起。

---

## 8. 已知限制

1. **结构化输出退化为 `additionalProperties: true`**：工具统一 `-> dict`，等于放弃字段级契约。
   后续可用 TypedDict / pydantic 升级。
2. **灌库幂等是「只增不删」**：彻底同步需 `python -m mes_ontology.loader --reset` 或重建卷。
3. **`find_entities` 的 `limit` 作用于命中的三元组行数**（一个实体通常占 1–3 行），不是实体数。
4. **`describe_entity` 的截断在当前数据量下触发不到**（单实体最多 17 条三元组，上限 200），属实现层预留。
5. **`graph_view` 的限额是节点 100 / 边 100**：d1 = 9/13、d2 = 36/66（均未截断）、d3 = 64/100（边截断）。
   **过滤已下推到 SQL**，限额预算等于「可见边」预算；边排序用
   `ORDER BY least(ns.d, no.d), greatest(ns.d, no.d), e.s, e.p, e.o`，`greatest` 保证**深图 ⊇ 浅图**。
6. **init 脚本只在空卷首次初始化时执行**：改 `docker/init/01-roles.sql` 后需 `docker compose down -v`。
7. **可视化依赖 cdnjs**：CDN 不可达或 SRI 不匹配时页面空白；图数据仍在 `web/graph.json`。
   布局用 vis-network 原生 `layout.hierarchical`（本数据是有向关系图，存在多父节点），
   取景用原生 `fit({minZoomLevel})`：宽视口整图可见，窄视口保底缩放 0.7 保证标签可读（可拖动或按「适应窗口」看全图）。
8. **Ontop 映射是原生 `.obda`**，字面量直接拼进 Turtle 模板——值里含 `"` `\` 换行 制表会破坏语法，
   生成器有守卫检查（当前 382 条字面量均干净）。换本体前先跑一次生成器。
9. **DSN 默认值里带口令**（`ro-demo` / `mes-demo`）：可用 `MES_DSN` / `MES_ADMIN_DSN` / `MES_SPARQL_ENDPOINT` 覆盖，
   投产前必须换成环境变量注入。
10. **Ontop 镜像构建需要外网**：JDBC 驱动在构建期从 Maven Central 下载（内网/离线环境构建会失败）。
    离线场景需改用内网制品源，或把驱动预置进本地镜像。
11. 本步**不做**：RAG/向量检索、数据权限（ABAC/RBAC）、本体编辑（接口只读）。
    （Agent Trace 已由 `mes_agent/` 补齐：运行事件实时推送 + 落盘 JSON，见 `docs/06-Agent交付使用文档.md`）

---

## 9. 换成本体知识库

1. 把公司本体导出成 TTL（OWL/RDFS + SHACL shapes）；
2. `docker compose up -d`；
3. `python -m mes_ontology.loader --ttl <你的.ttl> --shapes <你的 shapes.ttl>`；
4. `python -m mes_ontology.export_graph --identifier <某个实例的 code 或 IRI>`；
5. Ontop 侧重新生成映射：`.venv\Scripts\python.exe docker\ontop\generate_mapping.py`，
   然后 `docker compose up -d --force-recreate ontop`；
6. 重跑 `tests/smoke_test.py` —— T1/T2/T4/T5/T11/T17 的**具体数字是按测试本体写死的**，换数据后会失败，属预期。

`store.py` 里的谓词常量（`mes:name` / `mes:lotNo` / `mes:derivedFromLot` / `mes:consumesLot` /
`mes:producesLot` / `mes:value` / `mes:lowerLimit` / `mes:upperLimit` / `mes:hasParameter` /
`mes:inWorkOrder`）是**按当前本体写的**，换本体时需要相应调整。

---

## 10. Git 分支

```
main                          主线：基线 + SPARQL 数据层 + 工程化收口
feature/ontop-sparql-tool    SPARQL 数据层的原始开发分支（已推送留档）
feature/ontop-hardening      工程化收口：JDBC 构建化 + CI（已推送）
```

```powershell
git branch -v                 # 看分支
git checkout main             # 回到主线
git checkout feature/ontop-hardening
```

远程仓库：<https://github.com/blush-girl-ai/ontology-test>（`main` 为默认分支）。

---

## 11. CI（GitHub Actions）

工作流：`.github/workflows/ci.yml`，`push`（`main` / `feature/**`）与 `pull_request` 触发。

| job | 做什么 | 为什么 |
| --- | --- | --- |
| `lint` | `docker compose config -q` 校验编排文件 | 编排写错时**在 CI 就炸**，而不是等本地 `up -d` |
| | 重新跑 `generate_mapping.py` 并 `git diff --exit-code` | 本体 TTL 改了但映射没重新生成，是一个**静默**的坑：端点继续按旧映射返回结果，本地看不出来 |
| | `compileall` 字节码编译检查 | 语法错误不进主干 |
| `test` | compose 起 PG → **灌库** → 起 Ontop（走构建）→ `pytest tests/ -v` | 端到端验证：真实 PG、真实 Ontop 端点、真实 stdio 握手 |

本地复现：

```powershell
.venv\Scripts\python.exe -m pip install pytest
.venv\Scripts\python.exe -m pytest tests/ -v
```

`tests/test_suite.py` 是**最薄的一层包装**：项目原有三个测试脚本是独立脚本
（各自 `anyio.run(main)` + 自带逐条 PASS/FAIL），不是 pytest 风格的 `test_` 函数——
这是有意设计，脚本能脱离 pytest 直接跑。包装层不改动脚本，只用子进程执行并断言退出码，
失败时把脚本输出原样带出来。

> **注意**：`tests/loader_test.py` 会 TRUNCATE 后重灌数据，所以顺序是
> `smoke_test` → `stdio_test` → `loader_test`，不能调换。

> **注意**：**必须先灌库再起 Ontop**。Ontop 启动时会校验映射能否落到真实表上，
> 而 `triples` 表是 loader 建的；空库时先起 Ontop 会直接崩
> （`Cannot find relation "public"."triples"`），且不会自愈。
> 这个坑在本地看不到——本地表早就建好了，只有空库的 CI 才会暴露。

---

## 12. 验收用例与测试覆盖

| 用例 | 内容 | 落在哪 |
| --- | --- | --- |
| T0 | 授权时序：只读角色可读（1073 行）；**14 个工具**全部注册且带 `output_schema` | `smoke_test.py` |
| T1 | `schema_overview` 40 类 / 53 属性，含中文标签、父子关系、定义域/值域 | `smoke_test.py` |
| T2 | A02 forward `distinct_lots=6`，每行带 `paths`，不漏 `LOT-CUS-2612-01` | `smoke_test.py` |
| T3 | `LOT-CUS-2612-01` backward 走 `consumesLot` 返回 A01/A02；两路皆空时 `note` 明说 | `smoke_test.py` |
| T4 | 超差 2 项无重复 | `smoke_test.py` |
| T5 | `graph_view` 无词汇节点 / `rdf:type` 边 / 孤立节点；**d2 = 36/66 未截断**；d3 截断、**严格多于 d2 且边集 ⊇ d2** | `smoke_test.py` |
| T6 | 权限位 TEMP/INSERT/UPDATE/DELETE/TRUNCATE 全 `false`；实际 INSERT 与 `CREATE TEMP TABLE` 被拒 | `smoke_test.py` |
| T7 | 不存在实体、语法错误 SQL、非法 `direction` 均返回可读错误 | `smoke_test.py` |
| T8 | `pg_sleep(5)` 与 `SET statement_timeout='0'; SELECT pg_sleep(5)` 都在 3s 被取消 | `smoke_test.py` |
| T9 | 角色级 `statement_timeout = 3s` | `smoke_test.py` |
| T10 | 新 DDL 上重复灌库行数不增；`--reset` 后行数一致 | `loader_test.py` |
| T11 | DB 侧 `o_lang='zh'` 215 行、`o_datatype<>''` 101 行，分布精确为 dateTime 38 / decimal 46 / integer 17 | `smoke_test.py` |
| T12 | TTL 侧与 DB 侧的语言标签 / 数据类型出现次数逐一相等 | `loader_test.py` |
| T13 | 工单分支：按编码 / 按 IRI 均命中 2 项；良品工单 0 项；**不存在的工单返回 `not_found`** | `smoke_test.py` |
| T14 | `find_entities` 截断标记 | `smoke_test.py` |
| T15 | 真实 stdio 子进程握手、9 工具可见 | `stdio_test.py` |
| T16 | 逃生舱多语句返回全部结果集（不静默丢弃） | `smoke_test.py` |
| **T17** | **SPARQL 数据层**：ASK / SELECT 可用；写操作被拒；`entities_by_type` 含子类实例；拒绝前缀名 | `smoke_test.py` |
| **T18** | **本体一致性（TTL 层）**：1073 三元组；12 条工艺参数；超差恰为 A02 面密度+辊压厚度；4 条标准的上下限/单位逐条核对；16 个检验项的依据/实测来源/结论齐全，且**单项结论与「采集值 vs 标准上下限」独立复算一致**；检验单级 `inspectedAgainst` 已清空 | `ontology_test.py` |
| — | vis-network SRI 实算匹配；`web/graph.json` 与 `graph_view` 产出一致 | 手工核验 |

> **为什么 T11/T12 必须单独存在**：行数不变**不能**证明 lang/datatype 没被丢成 `''`——
> 若 loader 一律写 `''`，1073 行数不变，T1/T4/T10 **全部仍然通过**，缺陷会静默穿过整套验收。

> **为什么 T5 要断言「d3 严格多于 d2」且「d3 ⊇ d2」**：曾经边 `LIMIT` 作用在过滤前的原始边上，
> 导致 d2 与 d3 输出**完全相同**——depth 参数在 2 以上等于失效，而 `truncated=true` 照样返回。

---

## 13. 变更备注（工程化收口）

本节记录每一项改动**改了什么、为什么改、怎么验证**，方便回溯。

### 13.1 JDBC 驱动：入库二进制 → 构建时下载

| | 改前 | 改后 |
| --- | --- | --- |
| 驱动来源 | `docker/ontop/jdbc/postgresql-42.7.15.jar` **提交进 Git**（1.17 MB 二进制） | 构建期从 Maven Central 下载，**不入库** |
| 交付方式 | compose 挂载 `./docker/ontop/jdbc:/opt/ontop/jdbc:ro` | `docker/ontop/Dockerfile` 多阶段构建，驱动进镜像层 |
| 完整性校验 | 无 | 构建时 `sha256sum -c` 校验（值写死在 Dockerfile 的 ARG 里） |
| 供应链口径 | 与其它服务（digest 锁定）不一致 | 基础镜像 `FROM ontop/ontop@sha256:...` 同样 digest 锁定 |

**为什么用多阶段**：Ontop 基础镜像自带的 CA 根证书过旧，
`wget` 报 `cannot verify repo1.maven.org's certificate`。
alpine 阶段的 CA 是新的，下载后再用 sha256 兜底。

**验证**：`docker compose build ontop` 通过；镜像内
`sha256sum /opt/ontop/jdbc/postgresql.jar` = `9776fca6…8881`（与 Maven Central 官方
sha1 `b914f940…65c27` 交叉核对一致）；容器 healthy；SPARQL 端点仍返回 546 条事实。

### 13.2 CI：新增 GitHub Actions

新增 `.github/workflows/ci.yml`，两个 job：

- `lint`：`docker compose config -q` + **映射与本体同步校验** + `compileall`。
  同步校验是重点：本体 TTL 改了但没重跑生成器时，端点会继续按旧映射返回结果，
  **本地完全看不出来**——`git diff --exit-code` 能把它变成 CI 红灯。
- `test`：compose 起 PG + Ontop（走构建）→ 灌库 → `pytest tests/ -v`。

新增 `tests/test_suite.py` 作为 pytest 包装层，**不改动**原有三个独立测试脚本。
`pyproject.toml` 增加 `dev` 可选依赖组（`pytest>=8.0`）。

**验证**：本地按 CI 的命令逐条实跑——`compose config` exit 0、生成物 `git diff` 无差异、
`pytest tests/ -v` → **3 passed**（smoke 50/50、stdio 握手、loader 幂等+保真）。

### 13.3 分支与远程

- `feature/ontop-sparql-tool` 推送为**留档分支**（SPARQL 数据层的原始开发分支）。
- 新分支 `feature/ontop-hardening` 承载本轮工程化收口，完成后快进合并进 `main`。
- `main` 推到 <https://github.com/blush-girl-ai/ontology-test>，并设为默认分支。

> **注意**：仓库是 **PUBLIC**。`compose.yaml` 与 `.vscode/mcp.json` 里的
> `mes-demo` / `ro-demo` / `admin-demo` 是演示口令；投产前需改成环境变量注入。
