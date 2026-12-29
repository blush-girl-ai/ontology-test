-- 只在空卷首次初始化时执行（docker-entrypoint-initdb.d）。
-- 库名必须与 compose 的 POSTGRES_DB 一致。
-- 重要：此处不能用 GRANT SELECT ON ALL TABLES —— triples 由 loader 之后创建，
-- 空库上该语句命中 0 个对象。改用 ALTER DEFAULT PRIVILEGES 覆盖「将来创建的对象」，
-- 并由 loader 建表后再显式 GRANT（双保险，见方案 §9.1）。

CREATE ROLE ontology_ro LOGIN PASSWORD 'ro-demo';

GRANT CONNECT ON DATABASE ontology TO ontology_ro;
GRANT USAGE ON SCHEMA public TO ontology_ro;

-- 建表者是 postgres，默认权限只对创建者角色生效，必须显式 FOR ROLE postgres
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    GRANT SELECT ON TABLES TO ontology_ro;

-- 撤销临时表权限：否则只读角色仍可 CREATE TEMP TABLE 落盘中间数据
REVOKE TEMP ON DATABASE ontology FROM PUBLIC;

-- 角色级默认值（USERSET，可被 SET 覆盖）—— 只是默认值，不是护栏；
-- 真正的慢查询护栏是 store.run_query 里的定时器 conn.cancel()
ALTER ROLE ontology_ro SET statement_timeout = '3s';
