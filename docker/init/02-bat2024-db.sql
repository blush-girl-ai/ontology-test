-- 第二个数据源：bat2024 关系库 schema 本体（与 MES 演示库**物理隔离**）。
--
-- 为什么单独一个库：这份本体 44.6 万三元组、1766 类、7036 对象属性、52487 数据属性，
-- 与 MES 演示本体（1073 条、40 类）混在一张 triples 表里，
-- schema_overview 会变成 1800 类，既撑爆 LLM 上下文，也会让既有断言与 CI 全崩。
-- 一份库一份本体 = 一份事实来源；跨库不做 join，语义串味比查不到更糟。
--
-- 只在**空卷首次初始化**时执行；已有卷需要手动补建（见 README「重建第二库」）。

CREATE DATABASE ontology_bat2024;

\connect ontology_bat2024

GRANT CONNECT ON DATABASE ontology_bat2024 TO ontology_ro;
GRANT USAGE ON SCHEMA public TO ontology_ro;

-- 建表者是 postgres，默认权限只对创建者角色生效，必须显式 FOR ROLE postgres
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    GRANT SELECT ON TABLES TO ontology_ro;

-- 与主库同款护栏：只读角色不得落临时表
REVOKE TEMP ON DATABASE ontology_bat2024 FROM PUBLIC;
