"""独立验证 Ontop SPARQL 端点是否真的可用、数据是否与 PG 一致（只读）。"""
import json
import urllib.parse
import urllib.request

EP = "http://127.0.0.1:8080/sparql"
PREFIX = """PREFIX mes: <http://example.org/mes-battery#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
"""


def sparql(query, label):
    q = PREFIX + query
    url = EP + "?" + urllib.parse.urlencode({"query": q})
    req = urllib.request.Request(url, headers={"Accept": "application/sparql-results+json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
    except Exception as e:
        print(f"[FAIL] {label}: {type(e).__name__} {str(e)[:200]}")
        return None
    rows = data["results"]["bindings"]
    print(f"[ OK ] {label}: {len(rows)} 行")
    return rows


print("=== 1. 端点可达性 / 事实总数 ===")
r = sparql("SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }", "全图事实总数")
if r:
    print("      ->", r[0]["n"]["value"])

print("\n=== 2. 按谓词拆解：应与 PG triples 表的实例行一致 ===")
for pred, label in [("mes:name", "mes:name"), ("mes:lotNo", "mes:lotNo"),
                    ("mes:derivedFromLot", "mes:derivedFromLot"),
                    ("mes:consumesLot", "mes:consumesLot")]:
    r = sparql(f"SELECT (COUNT(*) AS ?n) WHERE {{ ?s {pred} ?o }}", f"{label} 计数")
    if r:
        print("      ->", r[0]["n"]["value"])

print("\n=== 3. 子类推理（本体语义层是否生效）===")
r = sparql("SELECT ?s ?n WHERE { ?s rdf:type mes:Equipment ; mes:name ?n } LIMIT 10", "mes:Equipment 子类实例")
if r:
    for row in r[:5]:
        print("      ", row["s"]["value"].rsplit("/", 1)[-1], row["n"]["value"])

print("\n=== 4. 数值比较（超差判定，xsd:decimal 映射是否正确）===")
r = sparql("""
SELECT ?name ?value ?lo ?up WHERE {
  ?p mes:value ?value ; mes:lowerLimit ?lo ; mes:upperLimit ?up ; mes:name ?name .
  FILTER (?value < ?lo || ?value > ?up)
}""", "参数超差")
if r:
    for row in r:
        print("      ", row["name"]["value"], row["value"]["value"], "区间", row["lo"]["value"], "-", row["up"]["value"])

print("\n=== 5. 中文检索 ===")
r = sparql('SELECT ?s ?n WHERE { ?s mes:name ?n . FILTER (CONTAINS(STR(?n), "涂布")) }', '名称含"涂布"')
if r:
    for row in r[:5]:
        print("      ", row["s"]["value"].rsplit("/", 1)[-1], row["n"]["value"])

print("\n=== 6. 批次追溯（derivedFromLot）===")
r = sparql("""
SELECT ?src ?derived WHERE {
  ?src mes:lotNo "CELL-LOT-2612-A02" ; mes:derivedFromLot ?derived .
}""", "A02 上游批次（derived 路径）")
if r:
    for row in r:
        print("      ", row["derived"]["value"].rsplit("/", 1)[-1])

print("\n=== 7. 数据类型与语言标签是否保留 ===")
r = sparql("SELECT ?n WHERE { ?s mes:name ?n } LIMIT 3", "名称语言标签")
if r:
    for row in r:
        print("      xml:lang =", row["n"].get("xml:lang"), "| datatype =", row["n"].get("datatype"), "|", row["n"]["value"])
