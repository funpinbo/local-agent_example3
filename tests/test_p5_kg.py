"""5편 그래프: 온톨로지, 정답 그래프, DB 트리거·검증 뷰, 재귀 질의, OWL/SHACL. PostgreSQL이 떠 있어야 한다."""

import uuid

import psycopg
import pytest

from kg.evaluate import ask, compare
from kg.gold import load_gold
from kg.ontology import load
from kg.store import KG, KGError


@pytest.fixture(scope="module")
def onto():
    return load()


@pytest.fixture()
def kg():
    k = KG(schema=f"kg_test_{uuid.uuid4().hex[:8]}")
    try:
        k.migrate()
    except Exception as e:  # noqa: BLE001
        pytest.fail(f"PostgreSQL에 붙지 못했습니다({k.dsn}): {e}")
    yield k
    k.drop()


@pytest.fixture(scope="module")
def gold_kg():
    k = KG(schema=f"kg_test_{uuid.uuid4().hex[:8]}")
    k.migrate()
    load_gold().into(k)
    yield k
    k.drop()


def test_ontology_structure(onto):
    assert onto.is_a("IncidentReport", "Document") and not onto.is_a("Document", "IncidentReport")
    assert set(onto.prop_descendants("describes")) == {"describes", "reportsOn", "records"}
    assert "doc_id" in onto.attrs_of("Policy")                          # 상위 클래스 속성 상속
    with pytest.raises(ValueError):
        onto.check_edge("doc:X", "Policy", "reportsOn", "Incident")      # 도메인 위반
    with pytest.raises(ValueError):
        onto.check_entity("doc:X", "Policy", {"title": "제목만"})         # 필수 doc_id 없음


def test_gold_conforms_to_ontology():
    g = load_gold()                                                       # 어기면 여기서 ValueError
    assert len(g.entities) > 150 and len(g.triples) > 350
    assert g.implicit < g.triples


def test_triggers_reject_bad_writes(kg):
    kg.upsert_entity("person:a", "Person", "가", {"name": "가"}, source="t")
    kg.upsert_entity("team:x", "Team", "엑스팀", {"name": "엑스팀"}, source="t")
    kg.upsert_entity("team:y", "Team", "와이팀", {"name": "와이팀"}, source="t")
    kg.upsert_entity("doc:A", "OperationDoc", "A", {"doc_id": "A", "title": "A"}, source="t")
    kg.upsert_entity("doc:B", "OperationDoc", "B", {"doc_id": "B", "title": "B"}, source="t")
    kg.upsert_edge("person:a", "memberOf", "team:x", source="t", extractor="t")
    with pytest.raises(KGError, match="functional"):                    # 소속은 하나
        kg.upsert_edge("person:a", "memberOf", "team:y", source="t", extractor="t")
    with pytest.raises(KGError, match="도메인"):                          # 팀은 팀에 소속되지 않는다(memberOf 도메인 Person)
        kg.upsert_edge("team:x", "memberOf", "team:y", source="t", extractor="t")
    with pytest.raises(KGError, match="레인지"):
        kg.upsert_edge("doc:A", "supersedes", "person:a", source="t", extractor="t")
    kg.upsert_edge("doc:B", "supersedes", "doc:A", source="t", extractor="t")
    with pytest.raises(KGError, match="순환|inverse"):                   # 서로 대체할 수 없다
        kg.upsert_edge("doc:A", "supersedes", "doc:B", source="t", extractor="t")
    with pytest.raises(psycopg.errors.RaiseException, match="허용 값"):    # 파이썬 검사를 건너뛴 SQL도 DB가 막는다
        kg.conn.execute("INSERT INTO entity(id,class,label,attrs) VALUES('doc:C','Policy','C','{\"doc_id\":\"C\",\"title\":\"C\",\"status\":\"모름\"}')")


def test_symmetric_stored_once(kg):
    for i in ("1", "2"):
        kg.upsert_entity(f"incident:{i}", "Incident", i, {}, source="t")
    kg.upsert_edge("incident:1", "similarTo", "incident:2", source="a", extractor="t")
    kg.upsert_edge("incident:2", "similarTo", "incident:1", source="b", extractor="t")
    assert len(kg.edges(prop="similarTo")) == 1
    assert kg.one("SELECT count(*) n FROM evidence WHERE edge_id IS NOT NULL")["n"] == 2


def test_retract_source_keeps_shared_facts(kg):
    kg.upsert_entity("person:a", "Person", "가", {"name": "가"}, source="gw")
    kg.upsert_entity("team:x", "Team", "엑스팀", {"name": "엑스팀"}, source="gw")
    kg.upsert_edge("person:a", "memberOf", "team:x", source="gw", extractor="g")
    kg.upsert_edge("person:a", "memberOf", "team:x", source="DOC-1", extractor="rule")
    kg.retract_source("DOC-1")
    assert kg.edges(prop="memberOf")                                    # 그룹웨어 근거가 남아 있다
    kg.retract_source("gw")
    assert not kg.edges() and kg.entity("person:a") is None


def test_gold_graph_has_no_violations(gold_kg):
    assert gold_kg.violations() == []


def test_graph_queries_on_gold(gold_kg):
    assert gold_kg.latest_version("doc:OPS-03") == "doc:OPS-03v2"
    assert gold_kg.latest_version("doc:POL-SEC") == "doc:POL-SEC"
    assert [r["id"] for r in gold_kg.follow("team:AI플랫폼팀", "partOf")] == ["team:기술본부"]
    paths = gold_kg.paths("incident:INC-1103", "incident:INC-1109")
    assert paths == [["incident:INC-1103", "similarTo", "incident:INC-1109"]]
    near = {r["id"] for r in gold_kg.neighborhood("incident:INC-1008", 1)}
    assert {"doc:INC-1008", "server:2호기", "doc:PUR-1014P"} <= near
    assert gold_kg.resolve("이재휘") == [{"id": "person:jaehwi", "class": "Person", "label": "이재휘"}]


def test_graph_questions_all_answered_on_gold(gold_kg):
    bad = [r for r in ask(gold_kg) if not r["ok"]]
    assert not bad, bad


def test_compare_counts_symmetric_once():
    g = load_gold()
    r = compare(g, set(g.triples) | {("incident:INC-1109", "similarTo", "incident:INC-1103")})
    assert r["precision"] == 1.0 and r["recall"] == 1.0


def test_shacl_agrees_with_db(onto):
    from kg.export import data_graph, shacl_validate
    g = load_gold()
    assert shacl_validate(onto, data_graph(onto, g.entities, g.triples))[0]
    broken = {t for t in g.triples if not (t[0] == "person:jaehwi" and t[1] == "memberOf")}
    ok, text = shacl_validate(onto, data_graph(onto, g.entities, broken))
    assert not ok and "memberOf" in text                                 # min 1 위반을 SHACL도 잡는다
