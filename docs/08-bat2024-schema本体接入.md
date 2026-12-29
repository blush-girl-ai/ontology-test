# 08 · bat2024 关系库 schema 本体的接入（数据库隔离）

> 本步交付：把老大给的 `ontology/bat2024-ontology.ttl`（32MB / 446,464 三元组）接进 Agent，
> 并且**用两个物理隔离的 PostgreSQL 库**承接两份语义完全不同的本体。
> 汇报用数字见 `docs/bat2024-schema-report.md`（由 `tools/bat2024_report.py` 生成）。

## 1. 这份本体到底是什么

先看清楚再动手，否则会把它当业务本体接，然后接错。

| 事实 | 数值 | 出处 |
| --- | ---: | --- |
| 三元组 | 446,464 | `ontology/bat2024-ontology.ttl` |
| 类 | 1,766 | = 物理表数（`phys:tableName` 去重后也是 1,766） |
| 标为 ObjectProperty 的属性 | 7,036 | 其中 1,651 个是双标主键列 |
| **真正的外键关系** | **5,385** | FOREIGN_KEY 5,346 + JOIN_TABLE 39 |
| 标为 DatatypeProperty 的属性 | 52,487 | = 字段数（`phys:columnName`） |
| 个体 | 10 | ≈ 0，**几乎不含业务数据** |
| 库内 schema | 1 | `FLXUSER` |
| 命名空间 | `urn:bat2024:onto:` / `urn:bat2024:phys:` | — |

建模口径：

- **类 = 一张物理表**：`phys:tableName` / `phys:primaryKey` / `phys:schemaName`，`rdfs:label` 是中文名（如 `在制品工单`），`skos:altLabel` 是驼峰名（如 `BatWipOrder`）。
- **对象属性 = 一条外键**：`rdfs:domain`/`rdfs:range` 指向两端类，`phys:fromColumns → phys:toColumns`，`phys:observedCardinality` 记 1:N / N:M。
- **数据属性 = 一个字段**：`phys:columnName` + `rdfs:range`（xsd 类型）。
- 中间表另有一套 `phys:joinTable` / `joinFromColumns` / `joinToColumns`。

**结论：这是「关系库物理 schema → 概念 schema」的转换结果，不是业务数据本体。**
它回答「有哪些表、哪些字段、表之间怎么连」，不回答「这批料实际投了多少」。

### 1.1 源本体的一个坑（必须写进代码口径）

1,651 个**主键列同时被标成 `owl:ObjectProperty` 和 `owl:DatatypeProperty`**
（它们有 `phys:columnName`，但没有 `phys:toTableName` / `phys:mappingStyle`）。

后果：直接按 `rdf:type` 归类，会凭空多出 1,651 条「有名字、没有目标表」的外键关系。
本项目的口径统一为**字段优先**（`mes_ontology/store.py::_kind_of_types`）：

- 标了 `DatatypeProperty` → 字段；
- 否则标了 `ObjectProperty` → 关系。

于是「对象属性 7,036」与「外键关系 5,385」的差就是那 1,651 个主键列。

## 2. 为什么必须是**两个库**，而不是一张表两个前缀

| 方案 | 后果 | 判定 |
| --- | --- | --- |
| 同一张 `triples` 表，命名空间区分 | `schema_overview` 变成 1,800+ 类，LLM 上下文直接爆；既有 40 类断言与 CI 全崩；`graph_view` 的词汇过滤要同时匹配两个命名空间 | ❌ |
| 同一库不同 schema（`mes` / `bat2024` 两张表） | 「一份事实来源」被拆成两张表；跨 schema join 需要显式跨表查询，语义串味 | ❌ |
| **两个 PostgreSQL 库** | 物理隔离：跨库连不上，串味不可能发生；两套只读授权独立；任一边挂了另一边不受影响 | ✅ |

隔离是**物理**的，不是约定。所以：

- `mes_ontology/store.py` 里出现**数据源注册表**（`SOURCES`），每个数据源 = 独立库 + 独立 DSN 环境变量 + 独立命名空间。
- 查询必须**显式带 `source`**；未注册的数据源直接报错，**不静默回落到默认库**。
- MCP 工具分成两组：业务语义组 9 个（读 `ontology`）、schema 语义组 5 个（读 `ontology_bat2024`）。返回结构不同，混成一个工具会让 Agent 在两种语义间误选字段。

```
mes_ontology/store.py
├── SOURCES = {"mes": …, "bat2024": …}
├── resolve_source() / dsn_for()        ← 隔离边界在这里
└── run_query(..., source="mes")        ← 既有调用默认不变，行为零变化
```

## 3. 新增的 5 个 schema 工具（方案 B）

| 工具 | 作用 | 输出量级 |
| --- | --- | --- |
| `schema_stats(source)` | 规模摘要：类/属性/表/外键/映射风格分布 | ~650 字符 |
| `schema_search(keyword, kind, limit, source)` | 按中文标签/英文名/物理表名/字段名检索 | 分页，上限 200 |
| `schema_class_detail(iri, source, offset, limit)` | 一个类（=一张表）：中文名、表名、主键、字段、外键 | 分页，单页 ≤500 字段 |
| `schema_property_detail(iri, source)` | 一个属性：字段/外键详情、起止列、基数 | ~800 字符 |
| `schema_table_map(keyword, limit, source)` | **关系库视角**：表 ↔ 类 ↔ 出向/入向外键 | ~2.5 KB |

设计上的三个取舍：

1. **不给 bat2024 生成 Ontop 映射。** 7,036 + 52,487 的属性规模下，`.obda` 会大到 Ontop 起不来；而且这份本体是 schema 本体，SPARQL 的子类推理价值有限（只有 25 条 subClassOf）。CI 的门禁「TTL 改了必须重新生成映射」因此**只覆盖 `ontology/mes-battery.ttl`**（`docker/ontop/generate_mapping.py` 里 TTL 路径是写死的）。
2. **不做全量导出。** `schema_overview` 那套「一次性返回全部类与属性」在 1,766 类 / 52,487 属性下不可用，所以新增工具全部是**分页 + 按需展开**（`schema_search` 的 `limit` 上限 200；`schema_class_detail` 的 `columns` 按 `offset`/`limit` 翻页，单页上限 500）。
3. **关键词先走谓词索引再回表。** 直接对 44.6 万行做 `ILIKE` + 多表 join 会超过 3 秒护栏（会被 `conn.cancel()` 掐掉）；先在 `rdfs:label` / `skos:altLabel` / `phys:tableName` / `phys:columnName` 上过滤出候选集（上限 4,000），再用 `s = ANY(...)` 回表，实测 2 秒内。
4. **检索结果按「类 → 关系 → 字段」排序。** 否则 `kind=all` 会被上万个字段属性淹没（实测「WIPORDER」命中 1,354 个字段 vs 33 个类），Agent 限 30 条就只看得到字段，看不到「有哪些表」。

### 3.1 宽表口径修正（实测发现的 bug）

首版 `schema_class_detail` 把「单页上限」当成了「这张表的字段总数」：

- 属性查询带 `LIMIT 61` → `BAT_PD_PRODUCT1`（真实 965 列）的 `column_count` 被报成 **61**（错的）；
- 字段列表再截在 40 → 模型以为字段就这么多；
- 模型于是开始**自己拼属性 IRI** 去补查，实测一次提问产生 20 次 `schema_property_detail` 调用，其中 **12 次 `not_found`**（猜的 `BatWipOrder_STATUS`、`BatWipOrder_QUANTITY` 等根本不存在）。

修正后的口径：

| 项 | 修正前 | 修正后 |
| --- | --- | --- |
| `column_count` / `relation_count` | 本页取到的条数（假数字） | **真实总数**（全量属性算） |
| `columns` | 固定前 40 个 | 分页：`offset` + `limit`（≤500），返回 `next_offset` / `has_more_columns` |
| 字段 `iri` | 不给 | 每个字段都带 `iri`，可直接喂给 `schema_property_detail` |
| 属性上限 | `LIMIT 61` | 无上限（实测最宽的类 965 个属性，查询 94 ms） |

外键与字段是**分开取**的：早先 `LIMIT 61` 按 IRI 字母序取，列名排在关系前面，宽表的外键会被整个挤掉；
现在字段与关系分别判定（字段优先口径不变），`relation_count` 同样是真值。

效果（同一个问题，BAT_WIP_ORDER 的字段与外键）：

| | 修正前 | 修正后 |
| --- | --- | --- |
| 工具调用次数 | 20 | 4 |
| `not_found` | 12 | **0** |
| 列出的字段 | 45 / 51（缺 6 个） | **51 / 51** |

修正后模型自己翻页两次（`offset=0`、`offset=40`）取全字段，并如实标注「该库不含业务数据」。

## 4. 方案 A：查询脚本与汇报统计

`tools/bat2024_report.py` —— 把本体变成一页可直接进汇报材料的数字：

- 规模总览与映射风格分布；
- 表名前缀分布（`BAT_*` 340 张、`WIP_*` 78 张…）= 业务域切分；
- 宽表排行（`BAT_PD_PRODUCT1` 965 个字段…）；
- 关系枢纽表（`ARCHIVE_` 被 824 个外键引用，是公共归档表）；
- 核心表样例：`BAT_WIP_ORDER`（在制品工单）的字段与外键；
- 与 MES 演示本体的对照表（两个库、两种语义）。

统计口径全部走 `mes_ontology.store.run_query(source="bat2024")`，
**不另写连接串与查询**，避免与 MCP 工具产生第二份口径。

```powershell
.venv\Scripts\python.exe tools\bat2024_report.py --out docs\bat2024-schema-report.md
```

## 5. 怎么把这份本体灌进第二个库

```powershell
# 1) 建库（空卷首次初始化时由 docker/init/02-bat2024-db.sql 自动完成；
#    已有卷手动补建：docker exec -i mes-ontology-pg psql -U postgres -d postgres -c "CREATE DATABASE ontology_bat2024;"）
# 2) 灌数据（44.6 万条；注意 --no-validate：这份本体没有 SHACL 形状文件）
.venv\Scripts\python.exe -m mes_ontology.loader `
    --ttl ontology\bat2024-ontology.ttl `
    --dsn "host=127.0.0.1 port=5434 dbname=ontology_bat2024 user=postgres password=mes-demo" `
    --no-validate
# 3) 授权只读角色（loader 已做，这里复核）
docker exec mes-ontology-pg psql -U postgres -d ontology_bat2024 -c "GRANT SELECT ON triples TO ontology_ro;"
```

> `--no-validate` 不是图省事：MES 演示本体有 `ontology/mes-battery-shapes.ttl` 做 SHACL 闸门，
> 而这份 schema 本体**没有**形状文件；SHACL 闸门是为「业务事实」设计的，
> 对「表/列清单」没有意义。

## 6. 测试

`tests/schema_test.py`（34 条断言，已进 `tests/test_suite.py`）守的是**结构性**结论：

1. 两个数据源注册了、DSN 不同、命名空间不同、环境变量独立；
2. 未注册的数据源报错，不静默回落；
3. MES 库仍是 1,073 条 / 40 类，且不含 `urn:bat2024:onto:` 词汇；
4. bat2024 库计数与 **TTL 独立复算**一致（不采信数据库自述）；
5. 中文关键词能命中类、字段名能命中数据属性、非法 `kind` 被拒；
6. 类/属性详情给出表名、主键、起止列、目标表；
7. 表反查的关系只含外键，不含字段；
8. **宽表口径**：`column_count` 是真实总数（965）、字段带 `iri`、分页翻完不重不漏。

**CI 不灌 bat2024 库**（44.6 万三元组 + rdflib 解析 32MB Turtle 在 GitHub runner 上
内存与耗时风险高），所以第 4–7 组在 CI 里整体 **SKIP**（打印 `SKIP` 而不是假通过）；
本地跑过 §5 的灌库命令后即为完整版。

## 7. 还没做 / 明确不做的事

- **不做 Ontop 映射**（理由见 §3.1）。
- **不把 bat2024 的表结构自动对齐到 MES 业务语义**。这是**建模**动作（哪张 BAT 表对应 MES 的「工单」），要人拍板；本步只把两边的结构都摆出来。
- **不跨库 join**。两个库之间没有查询路径，是刻意的。
- **不把 44.6 万三元组灌进 MES 演示库**（会毁掉既有基线与 CI）。
