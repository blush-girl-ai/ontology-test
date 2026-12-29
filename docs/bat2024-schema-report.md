# bat2024 关系库 schema 本体 · 汇报统计

- 数据源：`bat2024`（独立 PostgreSQL 库，与 MES 演示库物理隔离）
- 命名空间：词汇 `urn:bat2024:onto:` / 物理映射 `urn:bat2024:phys:`
- 规模：**446,464 三元组**，59,671 个主语

## 1. 规模总览

| 指标 | 数量 | 含义 |
| --- | ---: | --- |
| 类 | 1,766 | 物理表 |
| 标为 ObjectProperty 的属性 | 7,036 | 含 1,651 个双标主键列 |
| 真正的外键关系 | 5,385 | FOREIGN_KEY + JOIN_TABLE |
| 数据属性 | 52,487 | 字段 |
| 个体 | 10 | 几乎没有业务数据 |
| 物理表 | 1,766 | 去重后的表名 |
| 库内 schema | 1 | FLXUSER |

映射风格分布（`phys:mappingStyle`）：

| 风格 | 数量 | 含义 |
| --- | ---: | --- |
| FOREIGN_KEY | 5,346 | 直接外键 → 对象属性 |
| TABLE | 1,766 | 一张表 → 一个类 |
| JOIN_TABLE | 39 | 中间表 → N:M 关系 |

> 结论：这份本体是**关系库物理 schema 的概念化**，不是业务数据本体。类=表、对象属性=外键、数据属性=字段，个体仅 10 个。

> ⚠️ 源本体的一个建模细节：**1,651 个主键列同时被标成 ObjectProperty 与 DatatypeProperty**（有 `phys:columnName`，但没有 `phys:toTableName` / `mappingStyle`）。所以按 `rdf:type` 数对象属性会得到 7,036，而真正的外键关系是 5,385（差 1,651）。本项目的查询层按「字段优先」口径归类（`store._prop_kind`）。

## 2. 表名前缀分布（体量最大的几个业务域）

| 前缀 | 表数 |
| --- | ---: |
| BAT_* | 340 |
| WIP_* | 78 |
| RESOURCE_* | 61 |
| PROCESS_* | 47 |
| TRANSACTION_* | 44 |
| PRODUCT_* | 36 |
| DISPOSITION_* | 35 |
| WORK_* | 29 |
| EMPLOYEE_* | 28 |
| OPERATION_* | 27 |
| ORDER_* | 27 |
| COUNT_* | 23 |

## 3. 字段最多的表（宽表）

| 物理表 | 中文名 | 字段数 | 出向外键 | 主键 |
| --- | --- | ---: | ---: | --- |
| `BAT_PD_PRODUCT1` | 产品批次数据（BAT_PD_PRODUCT1） | 965 | 1 | FUID |
| `BAT_PD_PRODUCT` | 产品批次数据 | 405 | 1 | FUID |
| `BAT_PD_PRODUCT2` | 产品批次数据（BAT_PD_PRODUCT2） | 405 | 1 | FUID |
| `BAT_PD_PRODUCT3` | 产品批次数据（BAT_PD_PRODUCT3） | 405 | 1 | FUID |
| `BAT_PD_PRODUCT4` | 产品数据扩展表 | 405 | 1 | FUID |
| `BAT_PD_PROCESS` | 批次流程 | 305 | 1 | FUID |
| `BAT_PD_PROCESS1` | 批次工序记录 | 305 | 1 | FUID |
| `BAT_PD_PROCESS2` | 批次工艺过程 | 305 | 1 | FUID |
| `BAT_PD_PROCESS3` | 批次工序数据 | 305 | 1 | FUID |
| `BAT_PD_PROCESS4` | 批次工序数据4 | 305 | 1 | FUID |
| `TRANSACTION_HISTORY_MATERIAL` | 物料事务历史 | 170 | 3 | ID |
| `DB_ACTIVITY` | 活动（DB_ACTIVITY） | 141 | 2 | ID |
| `TRANSACTION_HISTORY_WIP` | 在制品事务历史 | 131 | 2 | ID |
| `BAT_PRODUCTPARA_D_P1AE_P1C1F01` | 产品参数记录（BAT_PRODUCTPARA_D_P1AE_P1C1F01） | 117 | 1 | ID |
| `LABOR_AUDIT` | 工时审计 | 114 | 4 | ID |

## 4. 被引用最多的表（关系枢纽）

| 物理表 | 入向外键数 |
| --- | ---: |
| `ARCHIVE_` | 824 |
| `TEXT` | 270 |
| `UNIT` | 174 |
| `UOM` | 154 |
| `FACILITY` | 142 |
| `EMPLOYEE` | 125 |
| `PRODUCT` | 97 |
| `REASON_CODE` | 93 |
| `RESOURCE_` | 93 |
| `WAREHOUSE_LOCATION` | 74 |
| `OPERATION` | 72 |
| `WORK_CENTER` | 62 |
| `GROUP_` | 60 |
| `PROCESS` | 56 |
| `LOT_NO` | 56 |

## 5. 核心表样例：BAT_WIP_ORDER（在制品工单）

- 类 IRI：`urn:bat2024:onto:BatWipOrder`
- 中文名：在制品工单
- 物理表：`BAT_WIP_ORDER`（库 `FLXUSER`）
- 主键：ID
- 字段数：51；外键关系：1

外键关系：

| 属性 | 目标表 | 起止列 | 基数 |
| --- | --- | --- | --- |
| `BatWipOrder_WipOrderType` | WIP_ORDER_TYPE | WIPORDERTYPE → WIPORDERTYPE | 1:N |

部分字段：

| 字段 | 类型 |
| --- | --- |
| ACTIVE | integer |
| ALERTTIME | string |
| ARCHIVEID | decimal |
| BATCHPASSRATEPULL | integer |
| BOMNUMBER | string |
| CLOSETIME | string |
| CREATEDBY | string |
| CREATEDON | string |
| CUSTOMERDESC | string |
| CUSTOMERNO | string |
| CUSTOMERORDERLINENO | string |
| CUSTOMERORDERNO | string |
| DISPATCHERNAME | string |
| FIRSTLOT | decimal |
| FUID | string |
| ID | decimal |
| INVESTMENTQUANTITY | decimal |
| LASTARCHIVEDBY | string |
| LASTARCHIVEON | string |
| LASTDELETEDBY | string |

## 6. 与 MES 演示本体的关系

| 本体 | 库 | 语义 | 三元组 | 类 | 个体 |
| --- | --- | --- | ---: | ---: | ---: |
| MES 演示本体 | `ontology` | 业务语义（批次/工单/参数/检验） | 1,073 | 40 | 106 |
| bat2024 schema 本体 | `ontology_bat2024` | 物理结构语义（表/列/外键） | 446,464 | 1,766 | 10 |

两者**不混表、不混查**：事实来源各自独立，需要把关系库 schema 对齐到 MES 业务语义时，在建模层做映射，不在查询层 join。
