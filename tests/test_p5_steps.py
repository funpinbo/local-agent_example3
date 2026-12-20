"""5편 실습 스크립트(steps/p5_*.py)와 리랭킹·쿼리 재작성의 로직. 가짜 임베더·가짜 모델, GPU 없이."""

import json
from dataclasses import replace

import pytest

from etl.embed import FakeEmbedder
from etl.pipeline import run
from rag.rerank import LLMReranker, Pipeline, multi_query
from tests.test_p5_docs_mcp import loaded  # noqa: F401  (문서 39개를 임시 스키마에 적재하는 준비물)


@pytest.fixture(scope="module")
def stores(loaded):  # noqa: F811
    from etl.load_pg import DocsStore
    from kg.store import KG
    store = DocsStore(docs_schema=loaded.docs_schema, etl_schema=loaded.etl_schema)
    kg = KG(schema=loaded.kg_schema)
    yield store, kg
    store.close()
    kg.close()


def test_reranker_orders_by_model_and_keeps_the_rest():
    hits = [{"chunk_id": f"D:fixed:{i:03d}", "doc_id": "D", "title": "문서", "text": f"본문 {i}"} for i in range(5)]
    rr = LLMReranker(generate=lambda prompt, schema: json.dumps({"order": [3, 1, 99, 3]}))
    out = rr.rerank("질문", hits, k=4)
    assert [h["chunk_id"][-1] for h in out] == ["2", "0", "1", "3"]          # 모델이 고른 3·1번, 나머지는 원래 순서
    broken = LLMReranker(generate=lambda prompt, schema: "JSON이 아님")
    assert broken.rerank("질문", hits, k=2) == hits[:2] and broken.failed == 1


def test_rewrite_and_multi_query(stores):
    from rag.search import Searcher
    store, kg = stores
    s = Searcher(store, FakeEmbedder(), "fixed", kg=kg)
    rr = LLMReranker(generate=lambda prompt, schema: json.dumps(
        {"queries": ["서버 중단 장애 메모리 부족", "서버 중단 장애 메모리 부족", ""]} if "검색어" in prompt else {"order": [2, 1]}))
    assert rr.rewrite("GPU 메모리가 터져서 서버가 죽었어") == ["GPU 메모리가 터져서 서버가 죽었어", "서버 중단 장애 메모리 부족"]
    hits = multi_query(s, rr.rewrite("GPU 메모리가 터져서 서버가 죽었어"), k=5)
    assert len(hits) == 5 and len({h["chunk_id"] for h in hits}) == 5
    pipe = Pipeline(s, rr, pool=6)
    base = s.search("요청 로그 보관 기간", "hybrid", 6)
    assert [h["chunk_id"] for h in pipe.search("요청 로그 보관 기간", "rerank", 2)] == [base[1]["chunk_id"], base[0]["chunk_id"]]
    assert len(pipe.search("요청 로그 보관 기간", "rewrite+rerank", 3)) == 3


def test_llm_pass_over_unchanged_docs_and_graph_report(loaded, stores):  # noqa: F811
    from etl.llm_extract import LLMExtractor
    from kg.gold import load_gold
    from steps import p5_graph
    store, kg = stores
    gold = load_gold()
    before = p5_graph.snapshot(kg, gold)
    assert before["by_origin"]["implicit"]["tp"] == 0

    def fake(prompt, schema):
        if "문서 (MTG-1009," in prompt:          # 회의 결정 → 품의서 (글에 직접 없는 관계) + 지어낸 근거 하나
            return json.dumps({"triples": [
                {"subject": "decision:MTG-1009#1", "relation": "ledTo", "object": "doc:PUR-1014P",
                 "evidence": "GPU 메모리 모니터링 SaaS 라이선스를 구매한다"},
                {"subject": "decision:MTG-1009#2", "relation": "ledTo", "object": "doc:PUR-1014P", "evidence": "문서에 없는 문장입니다"},
                {"subject": "decision:MTG-1009#1", "relation": "ledTo", "object": "doc:없는문서", "evidence": "GPU 메모리 모니터링"}]})
        return json.dumps({"triples": []})

    llm = LLMExtractor(generate=fake)
    rep = run(replace(loaded, llm=llm, llm_all=True, reset=False))
    assert rep.files["unchanged"] == 39 and len(llm.prompts) == 39            # 안 바뀐 문서에도 모델을 불렀다
    o = p5_graph.report(kg, gold, before, llm, rep, 1.0)
    assert [e["triple"] for e in o["llm"]["edges"]] == [["decision:MTG-1009#1", "ledTo", "doc:PUR-1014P"]]
    assert o["llm"]["edges"][0]["implicit"] and o["after"]["by_origin"]["implicit"]["tp"] == 1
    whys = {w for w, _, _ in o["llm"]["rejected_by_reason"]}
    assert "근거 구절이 문서에 없음" in whys and "후보에 없는 id" in whys
    assert "규칙 + 모델" in p5_graph.summary(o)
    # 모델 없이 다시 돌려도 모델이 이은 관계는 남고, 걷어 내면 사라진다
    run(replace(loaded, reset=False))
    assert ("decision:MTG-1009#1", "ledTo", "doc:PUR-1014P") in kg.triples()
    kg.retract_extractor("llm:kanana")
    assert ("decision:MTG-1009#1", "ledTo", "doc:PUR-1014P") not in kg.triples()


def test_ocr_cell_accuracy_and_ops_diff():
    from steps import p5_ocr, p5_ops
    body, cells = p5_ocr.source_of("SCN-1104_equipment_out")
    assert ("신청자", "이재휘 (선임)") in cells and "항목" not in dict(cells) and "(서명)" not in body
    acc, wrong = p5_ocr.cell_accuracy(cells, "신청 부서 AI플랫폼팀 신청자 이 재 휘 (선임) 반출 장비 휴대용 전력 측정기 1대 (차산번호 NG-EQ-0417)")
    assert wrong == ["반출 장비", "반출 기간", "반출 장소", "사유", "반입 확인"] and acc == round(2 / 7, 3)
    a = {"docs": {"A": "1", "B": "1"}, "chunks": {"A:0": "x", "B:0": "y"}, "embeddings": 2, "edges": {("a", "p", "b")},
         "entities": {"a", "b"}, "evidence": 3}
    b = {"docs": {"A": "2"}, "chunks": {"A:0": "z"}, "embeddings": 3, "edges": set(), "entities": {"a"}, "evidence": 1}
    d = p5_ops.diff(a, b)
    assert d["docs_removed"] == ["B"] and d["docs_changed"] == ["A"] and d["chunks_changed"] == ["A:0"]
    assert d["edges_removed"] == ["a p b"] and d["entities_removed"] == ["b"] and d["embeddings"] == 1
