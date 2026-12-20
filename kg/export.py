"""온톨로지·그래프를 표준 형식(RDF/OWL, SHACL)으로 내보낸다.

    python -m kg.export                       # 정답 그래프로: kg/out/ontology.ttl, shapes.ttl, gold.ttl + pySHACL 검증
    python -m kg.export --schema kg           # DB에 적재한 그래프로 (data.ttl)

Postgres 테이블이 기준이지만, 같은 그래프를 OWL로 내보내 Protégé에서 열어 보고 SHACL로 한 번 더 검사할 수 있게 한다.
DB 트리거와 SHACL이 같은 결론을 내야 한다(tests/test_p5_kg.py).
"""

from __future__ import annotations

import argparse
from pathlib import Path
from urllib.parse import quote

from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.collection import Collection
from rdflib.namespace import OWL, RDF, RDFS, SH, XSD

from kg.ontology import Ontology, load

OUT = Path(__file__).with_name("out")
XSD_OF = {"string": XSD.string, "text": XSD.string, "int": XSD.integer, "decimal": XSD.decimal,
          "date": XSD.date, "datetime": XSD.dateTime, "bool": XSD.boolean}


def ns(onto: Ontology) -> tuple[Namespace, Namespace]:
    return Namespace(onto.ns), Namespace(onto.data_ns)


def iri(data: Namespace, ent_id: str) -> URIRef:
    return data[quote(ent_id, safe=":/")]


def ontology_graph(onto: Ontology) -> Graph:
    O, _ = ns(onto)
    g = Graph()
    g.bind("o", O)
    g.bind("owl", OWL)
    g.add((URIRef(onto.ns.rstrip("#")), RDF.type, OWL.Ontology))
    g.add((URIRef(onto.ns.rstrip("#")), OWL.versionInfo, Literal(onto.version)))
    for c in onto.classes.values():
        g.add((O[c.name], RDF.type, OWL.Class))
        g.add((O[c.name], RDFS.label, Literal(c.label, lang="ko")))
        if c.parent:
            g.add((O[c.name], RDFS.subClassOf, O[c.parent]))
        for a, spec in c.attrs.items():
            g.add((O[a], RDF.type, OWL.DatatypeProperty))
            g.add((O[a], RDFS.range, XSD_OF[spec["type"]]))
    for p in onto.props.values():
        P = O[p.name]
        g.add((P, RDF.type, OWL.ObjectProperty))
        g.add((P, RDFS.label, Literal(p.label, lang="ko")))
        if p.parent:
            g.add((P, RDFS.subPropertyOf, O[p.parent]))
        for flag, t in (("functional", OWL.FunctionalProperty), ("inverse_functional", OWL.InverseFunctionalProperty),
                        ("transitive", OWL.TransitiveProperty), ("symmetric", OWL.SymmetricProperty)):
            if getattr(p, flag):
                g.add((P, RDF.type, t))
        if p.inverse:
            g.add((O[p.inverse], RDF.type, OWL.ObjectProperty))
            g.add((O[p.inverse], OWL.inverseOf, P))
        for side, cls in ((RDFS.domain, p.domain), (RDFS.range, p.range)):
            if len(cls) == 1:
                g.add((P, side, O[cls[0]]))
            else:                                    # 여러 클래스 중 하나 → owl:unionOf
                u = BNode()
                g.add((u, RDF.type, OWL.Class))
                lst = BNode()
                Collection(g, lst, [O[c] for c in cls])
                g.add((u, OWL.unionOf, lst))
                g.add((P, side, u))
    return g


def shapes_graph(onto: Ontology) -> Graph:
    """클래스마다 NodeShape 하나: 필수 속성, 관계의 레인지(sh:class / sh:or), 최소·최대 개수."""
    O, _ = ns(onto)
    g = Graph()
    g.bind("sh", SH)
    g.bind("o", O)
    S = Namespace(onto.ns.rstrip("#") + "/shapes#")
    for c in onto.classes.values():
        shape = S[c.name + "Shape"]
        g.add((shape, RDF.type, SH.NodeShape))
        g.add((shape, SH.targetClass, O[c.name]))
        for a, spec in c.attrs.items():
            ps = BNode()
            g.add((shape, SH.property, ps))
            g.add((ps, SH.path, O[a]))
            g.add((ps, SH.datatype, XSD_OF[spec["type"]]))
            if spec.get("required"):
                g.add((ps, SH.minCount, Literal(1)))
        for p in onto.props.values():
            if c.name not in p.domain:
                continue
            ps = BNode()
            g.add((shape, SH.property, ps))
            g.add((ps, SH.path, O[p.name]))
            if len(p.range) == 1:
                g.add((ps, SH["class"], O[p.range[0]]))
            else:
                alts = []
                for r in p.range:
                    b = BNode()
                    g.add((b, SH["class"], O[r]))
                    alts.append(b)
                lst = BNode()
                Collection(g, lst, alts)
                g.add((ps, SH["or"], lst))
            if p.functional:
                g.add((ps, SH.maxCount, Literal(1)))
            if p.min:
                g.add((ps, SH.minCount, Literal(p.min)))
    return g


def data_graph(onto: Ontology, entities: dict, triples, attrs: dict | None = None) -> Graph:
    """entities: {id: (class, label, attrs)}, triples: {(s, p, o)}. 엣지 속성은 RDF-star 대신 생략한다."""
    O, D = ns(onto)
    g = Graph()
    g.bind("o", O)
    g.bind("d", D)
    for eid, (cls, label, a) in entities.items():
        n = iri(D, eid)
        g.add((n, RDF.type, O[cls]))
        for anc in onto.ancestors(cls)[1:]:          # SHACL targetClass는 추론을 안 하므로 상위 클래스도 적는다
            g.add((n, RDF.type, O[anc]))
        g.add((n, RDFS.label, Literal(label, lang="ko")))
        spec = onto.attrs_of(cls)
        for k, v in (a or {}).items():
            g.add((n, O[k], Literal(v, datatype=XSD_OF[spec[k]["type"]]) if k in spec else Literal(v)))
    for s, p, o in triples:
        g.add((iri(D, s), O[p], iri(D, o)))
        parent = onto.props[p].parent
        while parent:                                 # 하위 속성 → 상위 속성도 적는다 (reportsOn → describes)
            g.add((iri(D, s), O[parent], iri(D, o)))
            parent = onto.props[parent].parent
    return g


def shacl_validate(onto: Ontology, data: Graph) -> tuple[bool, str]:
    from pyshacl import validate
    ok, _, text = validate(data, shacl_graph=shapes_graph(onto), ont_graph=ontology_graph(onto),
                           inference="none", abort_on_first=False, allow_warnings=True)
    return ok, text


def from_db(kg) -> tuple[dict, set]:
    ents = {r["id"]: (r["class"], r["label"], r["attrs"]) for r in kg.all("SELECT id, class, label, attrs FROM entity")}
    return ents, kg.triples()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", help="DB 스키마에서 읽는다 (없으면 정답 그래프)")
    a = ap.parse_args()
    onto = load()
    OUT.mkdir(exist_ok=True)
    ontology_graph(onto).serialize(OUT / "ontology.ttl", format="turtle")
    shapes_graph(onto).serialize(OUT / "shapes.ttl", format="turtle")
    if a.schema:
        from kg.store import KG
        kg = KG(schema=a.schema)
        ents, triples = from_db(kg)
        name = "data.ttl"
    else:
        from kg.gold import load_gold
        gold = load_gold(onto=onto)
        ents, triples = gold.entities, gold.triples
        name = "gold.ttl"
    data = data_graph(onto, ents, triples)
    data.serialize(OUT / name, format="turtle")
    ok, text = shacl_validate(onto, data)
    print(f"{OUT / name}: 트리플 {len(data)}개, SHACL {'통과' if ok else '위반 있음'}")
    if not ok:
        print(text[:3000])


if __name__ == "__main__":
    main()
