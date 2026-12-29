# Ontop：虚拟知识图谱（OBDA）SPARQL 端点

本目录是 `mes-ontology` 项目里 **Ontop** 服务的全部配置与生成物。

## Ontop 在这个项目里干什么

一句话：**把 PostgreSQL 里的关系数据变成一个能查 SPARQL 的知识图谱端点，数据不搬家。**

它是 OBDA（Ontology-Based Data Access， 基于本体的数据访问）引擎：

```
   SPARQL 查询
        │
        ▼
   Ontop 端点 ── 本体（TBox：类层次 / domain / range）
        │        └─ 映射（.obda：SQL ↔ RDF 的翻译规则）
        │                   │
        │                   ▼
        │            PostgreSQL 的 triples 表（只读执行）
        ▼
   结果（JSON / XML / CSV）
```

关键点：

- **不复制数据**。triples 表里没有 RDF 副本，Ontop 每次查询把 SPARQL **翻译成 SQL** 下推到 PG 执行。
- **本体是语义层**。`ontology-tbox.ttl` 提供类层次与属性约束，Ontop 据此做**子类推理**：
  实测 `?x a mes:Equipment` 能查出子类 `mes:Coater` / `mes:Roller` 的实例，
  端点合计 546 条事实 = 526 条实例行 + 20 条推理得出的 `rdf:type`。
- **对应 `docs/02-架构评审-可行性与商用.md` 里的生产化建议**：
  "数据留在 PG 关系表，用映射 + 本体 TTL 暴露 SPARQL 端点"。本目录就是这个方案的可运行落地。
  （`docs/03-方案-PG收口版.md` 当时写的是"本步不引入 Ontop"，现在它作为可选端点接进来了。）

## 目录内容

| 文件 | 作用 |
| --- | --- |
| `generate_mapping.py` | 生成器：从 `ontology/mes-battery.ttl` 拆出 TBox 并推导映射 |
| `ontology-tbox.ttl` | **生成物**：TBox 本体（284 条），作为 Ontop 的 `--ontology` |
| `mapping.obda` | **生成物**：原生映射（48 条规则），作为 Ontop 的 `--mapping` |
| `Dockerfile` | Ontop 镜像构建：多阶段下载 PostgreSQL JDBC 驱动并校验 sha256 |
| `.dockerignore` | 构建上下文只留 Dockerfile（本体/映射运行期挂载） |

> JDBC 驱动**不再入库**：由 `Dockerfile` 在构建期从 Maven Central 下载，
> 逐字节校验 sha256 后放进镜像的 `/opt/ontop/jdbc/`（官方镜像的 classpath 扫这个目录）。
> 改驱动版本要同时改 Dockerfile 里的 `POSTGRES_JDBC_VERSION` 与 `POSTGRES_JDBC_SHA256`。

`ontology-tbox.ttl` 与 `mapping.obda` 不要手工改，改本体后重新生成：

```powershell
cd D:\desk\study\work\test
.venv\Scripts\python.exe docker\ontop\generate_mapping.py
docker compose up -d --force-recreate ontop
```

> **漏跑生成器不会报错，端点只是继续按旧映射返回结果** —— 这是个静默的坑。
> CI 的 `lint` job 会重新生成一遍并 `git diff --exit-code`，把它变成红灯。

## 为什么 TBox 和实例要拆成两份

PG 的 triples 表里既有**词汇行**（类、属性、子类关系，280 条）也有**实例行**（526 条）。

如果映射覆盖全表、同时又把整个 TTL 当本体，同一事实会出现两次（本��断言 + 映射行），
查询结果出现重复行。拆开后：

- 词汇事实（类层次、domain/range、标签）→ 只来自 `ontology-tbox.ttl`
- 实例事实（个体的类型与属性值）→ 只来自 PG 的 triples 表

两者互补不重叠，语义与数据各司其职。

## 怎么用

服务已在 `compose.yaml` 中定义（`mes-ontology-ontop`），启动整个栈：

```powershell
cd D:\desk\study\work\test
docker compose up -d
```

| 地址 | 说明 |
| --- | --- |
| http://localhost:8080/ | Ontop 门户（官方 Web UI，可直接敲 SPARQL） |
| http://localhost:8080/sparql | SPARQL 1.1 Protocol 端点（只读查询） |

命令行查询：

```powershell
$q = [uri]::EscapeDataString('PREFIX mes: <http://example.org/mes-battery#> SELECT ?s ?n WHERE { ?s mes:name ?n } LIMIT 10')
Invoke-RestMethod "http://localhost:8080/sparql?query=$q" -Headers @{ Accept = 'application/sparql-results+json' }
```

已验证可用的查询类型：

- 子类推理：`?eq a mes:Equipment` → 含涂布机、辊压机等子类实例
- 数值比较：`FILTER (?value < ?lo || ?value > ?up)` → 参数超差判定（xsd:decimal 映射正确）
- 批次追溯：`?src mes:derivedFromLot ?derived`
- 中文检索：`FILTER (CONTAINS(STR(?name), "涂布"))`

## 踩坑记录（Ontop 5.5.0 实测）

1. **官方镜像不带 JDBC 驱动**。`ontop/ontop` 的启动脚本 classpath 是
   `$ONTOP_HOME/lib/*:$ONTOP_HOME/jdbc/*`，把驱动 JAR 放到 `/opt/ontop/jdbc/` 即可，
   不必改镜像。驱动版本 42.7.15，取自 Maven Central。

   本项目用 `Dockerfile` 多阶段构建在**构建期**完成这件事（仓库里不存二进制）：
   抓取阶段用 alpine（ontop 基础镜像自带的 CA 根证书过旧，wget 验不过
   Maven Central 的证书链，会报 `cannot verify repo1.maven.org's certificate`），
   下载后用 `sha256sum -c` 校验，再 `COPY` 进 Ontop 镜像。

2. **R2RML 的 `rr:columnName` 不被支持**：Ontop 5 内置的 optique 解析器会直接丢弃整个
   subjectMap，报 `A TriplesMap must have a SubjectMap`。只有 `rr:template` 可用。

3. **R2RML 的 `rr:template` 会把固定前缀当作 IRI 基址**：模板写 `"{o}"`（空前缀）时，
   Ontop 退回默认基址 `http://example.com/base/`，把完整 IRI 编码成
   `http://example.com/base/http%3A%2F%2Fexample.org%2F...` 这种废值。

4. **R2RML 的 SQL 视图里不能出现函数**：`replace()` / `substr()` / `split_part()` 都会让
   Ontop 无法判定项是 grounded 的（`The term was expected to be grounded`），整份映射加载失败。
   → R2RML + 纯列 + 固定前缀模板三者无法同时满足，除非**额外在 PG 里建视图**暴露本地名列。

5. **因此本项目改用 Ontop 原生映射（.obda）**：它做的是 Turtle 文本级替换，完整 IRI 原样通过，
   不需要动数据库。代价是字面量直接拼进 Turtle 模板，值里若含 `"` `\` 换行 制表 会破坏语法 ——
   生成器里有守卫检查，命中会直接报错（当前 382 条字面量均干净）。

6. **原生映射块内不允许 `#` 注释行**（`Unknown parameter name "#"`），注释只能写在块外。

7. **容器名与端口**：Ontop 占 `127.0.0.1:8080`，与 `mes-ontology` 现有服务（5434 / 5050）不冲突。

## 下一步（尚未实现）

- MCP Server 目前直连 PG 执行手写 SQL（`mes_ontology/store.py`）。若要用 Ontop，
  可把 `sparql_query` 工具改为打 SPARQL 端点，从而用本体词汇替代手写谓词常量。
- 将来接入**真实业务表**时，只需把 `mapping.obda` 换成对业务表的映射规则，
  triples 表这一层可以整体退役 —— 这正是 Ontop 相对"物化三元组"的价值。
