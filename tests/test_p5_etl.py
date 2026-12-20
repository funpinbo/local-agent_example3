"""5편 ETL: 형식별 추출, OCR, 메타데이터, 청킹, 전체 실행(Postgres·pgvector·Qdrant·그래프), 멱등·증분, 검색, LLM 추출 방어.

PostgreSQL이 떠 있어야 한다. 임베딩은 가짜(결정적), Qdrant는 qdrant-client의 로컬 폴더 모드, 그룹웨어는 임시 스키마 + API.
OCR 테스트는 Tesseract(한국어)가 있을 때만 돈다.
"""

import json
import re
import shutil
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from etl.chunk import make
from etl.clean import clean, ocr_fix
from etl.extract import discover, parse
from etl.metadata import evaluate_meta, from_content, load_register, with_register
from etl.ocr import Tesseract, cer
from etl.pipeline import Config, run
from etl.sources import fetch_groupware
from infra.groupware import db as gw_db
from infra.groupware.app import create_app
from infra.groupware.seed import USERS, seed
from kg.evaluate import ask, compare
from kg.gold import load_gold

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "corpus"
HAS_OCR = Tesseract().available()


@pytest.fixture(scope="module")
def files():
    return {f.path: f for f in discover(CORPUS)}


@pytest.fixture(scope="module")
def groupware():
    schema = f"gw_test_{uuid.uuid4().hex[:10]}"
    seed(gw_db.DSN, schema)
    with TestClient(create_app(schema=schema, notify_async=False)) as c:
        data = fetch_groupware(client=c)
    yield data
    gw_db.drop_schema(gw_db.DSN, schema)


@pytest.fixture(scope="module")
def env(tmp_path_factory, groupware):
    """문서 폴더 사본 + 임시 스키마 셋으로 한 번 적재한다. 증분 테스트가 사본을 고친다."""
    tmp = tmp_path_factory.mktemp("p5")
    root = tmp / "corpus"
    shutil.copytree(CORPUS, root, ignore=shutil.ignore_patterns("build.py", "README.md", "__pycache__"))
    tag = uuid.uuid4().hex[:8]
    cfg = Config(root=root, register=root / "manifest.yaml", groupware=groupware, embedder="fake",
                 ocr="tesseract" if HAS_OCR else None, qdrant=str(tmp / "qdrant"),
                 docs_schema=f"docs_test_{tag}", etl_schema=f"etl_test_{tag}", kg_schema=f"kg_test_{tag}")
    rep = run(cfg)
    yield {"cfg": cfg, "rep": rep, "root": root}
    from etl.load_pg import DocsStore
    from kg.store import KG
    DocsStore(docs_schema=cfg.docs_schema, etl_schema=cfg.etl_schema).drop()
    KG(schema=cfg.kg_schema).drop()


# ---------------------------------------------------------------- 추출
def test_formats_are_sniffed_not_guessed(files):
    by = {}
    for f in files.values():
        by[f.format] = by.get(f.format, 0) + 1
    assert by == {"md": 7, "docx": 21, "xlsx": 2, "pdf": 6, "scan": 3}       # 스캔 PDF는 글자층으로 가른다


def test_pdf_headers_footers_and_split_table(files):
    p = clean(parse(CORPUS, files["policy/security_policy.pdf"]))
    assert p.props == {"doc_no": "POL-SEC", "version": "3.2"}               # 머리글에서 번호와 판
    assert len(p.removed) == 15 and not any(re.search(r"- \d / 5 -", b.as_text()) for b in p.blocks)
    heads = [b.text for b in p.blocks if b.kind == "heading" and b.level == 2]
    assert [h.split()[0] for h in heads if h.startswith("제")] == [f"제{i}조" for i in range(1, 26)]
    assert "개정 이력" in heads                                               # 부칙 아래 소제목도 같은 단계
    appendix = next(b for b in p.blocks if b.kind == "table" and b.rows[0][0] == "시스템")
    assert len(appendix.rows) == 15 and appendix.rows[-1][0] == "소스 저장소"   # 두 쪽에 걸친 표가 하나로
    assert sum(1 for r in appendix.rows if r[0] == "시스템") == 1                # 다시 찍힌 머리글 줄은 빠짐
    assert any(b.kind == "list" and b.text.startswith("②") for b in p.blocks)  # ①②③이 항목으로 나뉨


def test_docx_xlsx_md(files):
    d = parse(CORPUS, files["incidents/INC-1008_server2_oom.docx"])
    assert d.props["author"] == "이재휘" and d.blocks[0].kind == "heading"
    assert any(b.kind == "table" and b.rows[1] == ["발생", "2026-10-08 16:02"] for b in d.blocks)
    x = parse(CORPUS, files["purchase/PUR-1118_gpu_quotes.xlsx"])
    t = next(b for b in x.blocks if b.kind == "table")
    assert t.rows[1][:2] == ["하늘시스템", "31,460,000"]                          # 숫자 서식을 살린다
    assert x.blocks[0].text == "GPU 서버 견적 비교표"                               # 병합된 제목 칸
    m = parse(CORPUS, files["llm_server/03_oom_v2.md"])
    assert any(b.kind == "table" and b.rows[0][0] == "서버" for b in m.blocks)


@pytest.mark.skipif(not HAS_OCR, reason="Tesseract(kor)가 없음")
def test_ocr_reads_scans_and_lexicon_fixes(files):
    eng = Tesseract()
    for name in ("SCN-1024_security_exception", "SCN-1104_equipment_out", "SCN-1020_security_pledge"):
        p = clean(parse(CORPUS, files[f"scans/{name}.pdf"], eng), [n for _, n, _, _ in USERS] + ["AI플랫폼팀", "보안팀"])
        src = re.sub(r"^---\n.*?\n---\n", "", (ROOT / "corpus_src" / "scans" / f"{name}.md").read_text(encoding="utf-8"), flags=re.S)
        src = re.sub(r"[|#]|---", "", src).replace("(서명)", "")
        assert cer(src, p.text()) < 0.3, name
        assert p.ocr["confidence"] > 75
    fixed, fixes = ocr_fix("신청 부서 시플 랫폼팀", ["AI플랫폼팀"])
    assert fixed == "신청 부서 AI플랫폼팀" and fixes


def test_metadata_from_files_then_register(files):
    reg = load_register(CORPUS / "manifest.yaml")
    people = {f"person:{u}": (n, t) for u, n, t, _ in USERS}
    metas = [from_content(clean(parse(CORPUS, f)), people) for f in files.values()]
    ev = evaluate_meta(metas, reg, list(files))
    assert ev["type"]["wrong"] == 0 and ev["doc_id"]["wrong"] == 0
    assert ev["doc_id"]["missing"] == 7                                     # md 운영 문서 7개는 번호가 파일에 없다
    m = with_register(metas[list(files).index("llm_server/03_oom.md")], reg["llm_server/03_oom.md"])
    assert m.doc_id == "OPS-03" and m.provenance["doc_id"] == "register"


def test_structure_chunks_keep_headings_and_tables(files):
    reg = load_register(CORPUS / "manifest.yaml")
    p = clean(parse(CORPUS, files["policy/security_policy.pdf"]))
    meta = with_register(from_content(p, {}), reg["policy/security_policy.pdf"])
    chunks = make(p, meta, "structure")
    c12 = next(c for c in chunks if "제12조" in " ".join(c.heading_path))
    assert c12.text.startswith("[정보보안 규정 > 제3장 로그 관리 > 제12조")
    tables = [c for c in chunks if c.kind == "table"]
    assert all(c.body.startswith("| ") and c.body.count("\n") >= 1 for c in tables)
    fixed = make(p, meta, "fixed")
    assert all(len(c.text) <= 500 for c in fixed)


# ---------------------------------------------------------------- 전체 실행
def test_pipeline_quality_checks_pass(env):
    rep = env["rep"]
    assert rep.files["new"] == 39 and rep.files["failed"] == 0
    errors = [c for c in rep.dq if not c["ok"] and c["level"] == "error"]
    assert not errors, errors
    assert not rep.rejected, rep.rejected[:5]
    assert rep.qdrant["structure"]["count"] == rep.docs["chunks_by_strategy"]["structure"]


def test_graph_against_gold(env):
    from kg.store import KG
    kg = KG(schema=env["cfg"].kg_schema)
    r = compare(load_gold(), kg.triples())
    assert r["precision"] >= 0.95, r["false_positive"]
    assert r["by_origin"]["groupware"]["recall"] == 1.0
    assert r["by_origin"]["content"]["recall"] >= (0.95 if HAS_OCR else 0.9), r["false_negative"]
    answered = {q["id"]: q["ok"] for q in ask(kg)}
    assert all(ok for qid, ok in answered.items() if qid not in ("g05", "g07", "g10")), answered
    # 근거가 조각까지 이어진다: 엣지 → 근거 → 조각 → 문서
    row = kg.one("SELECT v.chunk_id FROM edge e JOIN evidence v ON v.edge_id=e.id"
                 " WHERE e.src='incident:INC-1008' AND e.prop='affects'")
    assert row["chunk_id"] == "INC-1008:structure:000"


def test_rerun_changes_nothing(env):
    from kg.store import KG
    kg = KG(schema=env["cfg"].kg_schema)
    before = kg.triples()
    ev_before = kg.one("SELECT count(*) n FROM evidence")["n"]
    rep = run(env["cfg"])
    assert (rep.files["new"], rep.files["changed"], rep.files["deleted"]) == (0, 0, 0)
    assert rep.docs["new_embeddings"] == 0
    assert kg.triples() == before and kg.one("SELECT count(*) n FROM evidence")["n"] == ev_before
    assert rep.timings["extract"] < 0.5                                     # 다시 읽지 않았다 (OCR 포함)


def test_incremental_change_and_delete(env):
    from etl.load_pg import DocsStore
    from kg.store import KG
    cfg, root = env["cfg"], env["root"]
    p = root / "llm_server" / "05_search_api.md"
    p.write_text(p.read_text(encoding="utf-8").replace("새벽 2시로", "새벽 3시로"), encoding="utf-8")
    (root / "purchase" / "PUR-1105_laptop_quotes.xlsx").unlink()
    rep = run(cfg)
    assert (rep.files["changed"], rep.files["deleted"]) == (1, 1)
    assert rep.docs["new_embeddings"] >= 1
    store = DocsStore(docs_schema=cfg.docs_schema, etl_schema=cfg.etl_schema)
    assert any("새벽 3시로" in c["text"] for c in store.chunks("structure", ["OPS-05"]))
    assert not store.chunks(None, ["PUR-1105Q"])
    kg = KG(schema=cfg.kg_schema)
    assert kg.entity("doc:PUR-1105Q") is None and kg.entity("vendor:누리전자") is None   # 그 문서에만 나오던 것
    assert kg.entity("vendor:하늘시스템") is not None                                    # 다른 견적표에도 있음
    assert kg.edges("doc:OPS-05", "describes") == [{"src": "doc:OPS-05", "prop": "describes", "dst": "incident:INC-1110",
                                                    "attrs": {}, "confidence": 1.0, "extractor": "rule:cross"}]
    assert rep.qdrant["structure"]["count"] == rep.docs["chunks_by_strategy"]["structure"]
    runs = store.conn.execute("SELECT status FROM runs ORDER BY started_at").fetchall()
    assert [r["status"] for r in runs][-3:] == ["ok", "ok", "ok"]


def test_search_methods(env):
    from etl.embed import FakeEmbedder
    from etl.load_pg import DocsStore
    from kg.store import KG
    from rag.evaluate import evaluate
    from rag.search import Searcher
    cfg = env["cfg"]
    s = Searcher(DocsStore(docs_schema=cfg.docs_schema, etl_schema=cfg.etl_schema), FakeEmbedder(), "structure",
                 kg=KG(schema=cfg.kg_schema))
    res = evaluate(s, ["bm25", "fts", "hybrid"], 5)
    assert res["bm25"]["recall"] >= 0.7 and res["hybrid"]["recall"] >= 0.7
    top = s.search("OOM 대응 문서", "bm25", 10)
    assert "OPS-03" not in {h["doc_id"] for h in top}                        # 폐지된 판은 기본으로 뺀다
    assert "OPS-03" in {h["doc_id"] for h in s.search("OOM 대응 문서", "bm25", 10, include_retired=True)}
    assert "server:2호기" in s.graph_context("2호기 장애 원인")["seeds"]


def test_llm_extractor_guards(env):
    from etl.kg_extract import Context, extract_doc
    from etl.llm_extract import LLMExtractor
    from etl.resolve import Resolver
    root = env["root"]
    f = {x.path: x for x in discover(root)}["meetings/MTG-1009_oom_review.docx"]
    p = clean(parse(root, f))
    meta = with_register(from_content(p, {}), load_register(root / "manifest.yaml")[f.path])
    r = Resolver()
    r.add_person("person:jaehwi", "이재휘", "선임", "jaehwi")
    r.add_person("person:jiyoung", "박지영", "팀장", "jiyoung")
    ctx = Context(r, {"MTG-1009", "INC-1008", "OPS-03", "PUR-1014P"},
                  {"person:jaehwi": ("이재휘", "AI플랫폼팀"), "person:jiyoung": ("박지영", "AI플랫폼팀")})
    rule_x = extract_doc(p, meta, ctx)
    answer = {"triples": [
        {"subject": "decision:MTG-1009#1", "relation": "ledTo", "object": "doc:PUR-1014P",
         "evidence": "GPU 메모리 모니터링 SaaS 라이선스를 구매한다"},                         # 받는다
        {"subject": "decision:MTG-1009#1", "relation": "causedBy", "object": "doc:PUR-1014P", "evidence": "구매"},
        {"subject": "decision:MTG-1009#1", "relation": "ledTo", "object": "doc:NOPE", "evidence": "구매한다"},
        {"subject": "meeting:2026-10-09T13:00", "relation": "partOf", "object": "doc:PUR-1014P", "evidence": "OOM 장애 회고"},
        {"subject": "decision:MTG-1009#2", "relation": "ledTo", "object": "doc:PUR-1014P", "evidence": "위키에 대신 품의서를 올렸다"},
    ]}
    catalog = {"doc:PUR-1014P": {"class": "PurchaseProposal", "label": "GPU 모니터링 라이선스 구매 품의서",
                                 "date": "2026-10-14"}}
    llm = LLMExtractor(generate=lambda prompt, schema: json.dumps(answer, ensure_ascii=False), catalog=catalog)
    x = llm.extract(p, meta, ctx, rule_x)
    assert [(e["src"], e["prop"], e["dst"]) for e in x.edges] == [("decision:MTG-1009#1", "ledTo", "doc:PUR-1014P")]
    whys = [r["why"] for r in llm.rejected]
    assert any("허용하지 않은" in w for w in whys) and any("후보에 없는" in w for w in whys)
    assert any("도메인" in w for w in whys) and any("근거 구절" in w for w in whys)
    assert "doc:PUR-1014P" in llm.prompts[0]["prompt"]                       # 날짜가 가까운 품의서가 후보에 들어감


def test_msdf_dags(env, monkeypatch, tmp_path):
    """MSDF로 부르면: scan 결과가 그대로인 동안 ingest는 캐시, 검색·그래프는 DAG 하나씩."""
    from infra.msdf.services import agent
    cfg = env["cfg"]
    monkeypatch.setenv("ETL_DOCS_SCHEMA", cfg.docs_schema)
    monkeypatch.setenv("ETL_ETL_SCHEMA", cfg.etl_schema)
    monkeypatch.setenv("ETL_KG_SCHEMA", cfg.kg_schema)
    monkeypatch.setenv("GROUPWARE_URL", "http://127.0.0.1:9")        # 꺼진 그룹웨어 → 지난 응답으로
    from etl import sources
    monkeypatch.setattr(sources, "GROUPWARE_URL", "http://127.0.0.1:9")
    agent.close()
    agent.connect("local", db=tmp_path / "msdf.db")
    try:
        params = {"root": str(env["root"]), "embedder": "fake", "ocr": "tesseract" if HAS_OCR else ""}
        r1 = agent.fetch("doc_etl", params, timeout=300)
        assert r1["files"]["new"] == 0 and r1["files"]["changed"] == 0 and r1["rejected"] == 0
        assert r1["kg"]["edges"] > 300                                     # 그룹웨어 사실이 지난 응답으로 남아 있다
        r2 = agent.fetch("doc_etl", params, timeout=300)
        assert r2["run_id"] == r1["run_id"]                                # 캐시: 다시 적재하지 않음
        hits = agent.fetch("doc_find", {"q": "요청 로그 기본 보관 기간", "k": 3, "method": "hybrid",
                                        "strategy": "structure", "embedder": "fake"})
        assert hits and hits[0]["doc_id"] == "POL-SEC"
        sub = agent.fetch("graph_ctx", {"q": "2호기 장애"})
        assert "server:2호기" in sub["seeds"] and sub["chunk_ids"]
    finally:
        agent.close()
