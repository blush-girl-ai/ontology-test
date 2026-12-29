"""本体速查脚本：不用连数据库，直接在 TTL 上跑 SPARQL。

用途：拿到本体文件后快速回答两类问题——
  1. 本体里到底有哪些工艺参数实例？
  2. 哪些采集值超出了自己声明的上下限（超差）？

用法：
    python tools/ontology_probe.py                 # 用默认 ontology/mes-battery.ttl
    python tools/ontology_probe.py path/to.ttl     # 指定别的本体文件

> 为什么是 `tools/` 而不是 `tests/`：pytest 会收集 `test_*.py` 并在**收集期导入**模块，
> 模块级代码一旦依赖本机绝对路径，在 ubuntu CI 上会直接 collection error。
> 本脚本用**仓库相对路径**推导输入，故放在任何目录都能跑，也不被 pytest 收集。
"""

from __future__ import annotations

import os
import sys

from rdflib import Graph

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_TTL = os.path.join(ROOT, "ontology", "mes-battery.ttl")

Q_ALL_PARAMS = """
PREFIX mes: <http://example.org/mes-battery#>
SELECT ?p WHERE {
    ?p a mes:ProcessParameter .
}
"""

Q_OUT_OF_SPEC = """
PREFIX mes: <http://example.org/mes-battery#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>

SELECT ?param ?paramName ?val ?low ?high ?record ?wo
WHERE {
  ?param a mes:ProcessParameter ;
         mes:name ?paramName ;
         mes:value ?val ;
         mes:lowerLimit ?low ;
         mes:upperLimit ?high .
  ?record mes:hasParameter ?param ;
          mes:inWorkOrder ?wo .
  FILTER ( ?val < ?low || ?val > ?high )
}
"""

Q_INSPECTION_STANDARDS = """
PREFIX mes: <http://example.org/mes-battery#>
SELECT ?std ?name ?lo ?hi ?unit
WHERE {
  ?std a mes:InspectionStandard ;
       mes:name ?name ;
       mes:lowerLimit ?lo ;
       mes:upperLimit ?hi ;
       mes:unit ?unit .
}
ORDER BY ?std
"""

Q_INSPECTION_ITEMS = """
PREFIX mes: <http://example.org/mes-battery#>
SELECT ?item ?name ?result ?std ?param
WHERE {
  ?item a mes:InspectionItem ;
        mes:name ?name ;
        mes:itemResult ?result ;
        mes:judgedAgainst ?std ;
        mes:measuredParameter ?param .
}
ORDER BY ?item
"""


def main() -> int:
    ttl = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_TTL
    if not os.path.exists(ttl):
        print(f"[error] 找不到 TTL：{ttl}", file=sys.stderr)
        return 1

    g = Graph()
    g.parse(ttl, format="turtle")
    print(f"RDF 图总三元组数量：{len(g)}   （来源：{ttl}）")

    print("\n===== 全部工艺参数实例 =====")
    for row in g.query(Q_ALL_PARAMS):
        print(row.p)

    print("\n===== 超差工艺参数 =====")
    for row in g.query(Q_OUT_OF_SPEC):
        print(
            f"参数:{row.param},名称:{row.paramName},值:{row.val},"
            f"下限:{row.low},上限:{row.high}"
        )

    print("\n===== 检验标准（判定依据） =====")
    for row in g.query(Q_INSPECTION_STANDARDS):
        print(
            f"标准:{row.std},名称:{row.name},"
            f"下限:{row.lo},上限:{row.hi},单位:{row.unit}"
        )

    print("\n===== 检验项（单件级判定） =====")
    for row in g.query(Q_INSPECTION_ITEMS):
        print(
            f"检验项:{row.item},名称:{row.name},结论:{row.result},"
            f"依据:{row.std},实测来源:{row.param}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
