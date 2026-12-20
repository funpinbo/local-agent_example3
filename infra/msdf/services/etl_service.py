"""etl 서비스 (5편, 파일 이름이 etl.py면 etl 패키지를 가린다): 사내 문서 적재와 검색을 MSDF 결과물로 내놓는다.

    doc_etl     scan(문서 폴더 훑기) → ingest(바뀐 것만 적재, 실행 보고서)
    doc_find    find(질문, 방식) → 조각 목록 (hybrid · graph 등, 적재된 DB에서)
    graph_ctx   graph(질문) → 질문 속 이름 주변의 부분 그래프와 근거 조각

증분은 두 층이다. MSDF는 scan 결과가 그대로면 ingest를 다시 돌리지 않고(캐시), 파일이 바뀌면 watch가 invalidate("scan")을 부른다.
ingest가 돌면 그 안의 파이프라인이 파일 sha256을 보고 바뀐 파일만 다시 읽는다(etl/pipeline.py).
스키마·주소는 환경 변수로 받는다: ETL_DOCS_SCHEMA, ETL_ETL_SCHEMA, ETL_KG_SCHEMA, QDRANT_URL, GROUPWARE_URL.

remote 모드:  python infra/msdf/services/etl_service.py   (msdf up이 먼저 떠 있어야 한다)
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from ms_dataflow import action, invalidate, service, start

service("etl")

ROOT = Path(__file__).resolve().parents[3]
CORPUS = Path(os.getenv("CORPUS_ROOT", ROOT / "corpus"))


def _schemas() -> dict:
    return {"docs_schema": os.getenv("ETL_DOCS_SCHEMA", "docs"), "etl_schema": os.getenv("ETL_ETL_SCHEMA", "etl"),
            "kg_schema": os.getenv("ETL_KG_SCHEMA", "kg")}


@action(params=["root", "embedder", "ocr"], outputs=["files"])
def scan(root: str, embedder: str, ocr: str) -> dict:
    """문서 폴더의 파일 목록과 sha256. 여기 결과가 바뀌지 않으면 MSDF가 ingest를 캐시로 건너뛴다.
    MSDF에서는 첫 단계만 params를 받으므로 적재 설정(embedder, ocr)도 여기서 받아 넘긴다."""
    from etl.extract import discover
    base = (CORPUS / root) if root not in ("", ".") else CORPUS
    return {"root": str(base), "embedder": embedder, "ocr": ocr,
            "files": [{"path": f.path, "sha256": f.sha256, "format": f.format} for f in discover(base)]}


@action(inputs=["files"], outputs=["report"])
def ingest(files: dict) -> dict:
    from etl.pipeline import Config, run
    from etl.sources import fetch_groupware
    base, embedder, ocr = Path(files["root"]), files["embedder"], files["ocr"]
    try:
        gw = fetch_groupware()
    except Exception as e:                         # 그룹웨어가 꺼져 있어도 문서는 적재한다
        print(f"[etl] 그룹웨어 연결 실패, 문서만 적재: {e}", flush=True)
        gw = None
    rep = run(Config(root=base, register=base / "manifest.yaml", embedder=embedder, ocr=ocr or None,
                     qdrant=os.getenv("QDRANT_URL") or None, groupware=gw, **_schemas()))
    return {"run_id": rep.run_id, "files": rep.files, "docs": rep.docs, "kg": {k: rep.kg[k] for k in ("entities", "edges")},
            "dq": [{"name": c["name"], "ok": c["ok"], "detail": c["detail"]} for c in rep.dq],
            "rejected": len(rep.rejected), "timings": rep.timings, "scanned": len(files["files"])}


def _searcher(strategy: str, embedder: str):
    from etl import embed
    from etl.load_pg import DocsStore
    from kg.store import KG
    from rag.search import Searcher
    s = _schemas()
    q = None
    if os.getenv("QDRANT_URL"):
        from etl.load_qdrant import QdrantSink
        q = QdrantSink.connect(os.environ["QDRANT_URL"])
    return Searcher(DocsStore(docs_schema=s["docs_schema"], etl_schema=s["etl_schema"]), embed.get(embedder),
                    strategy, qdrant=q, kg=KG(schema=s["kg_schema"]))


@action(params=["q", "k", "method", "strategy", "embedder"], outputs=["hits"], fresh_for="5s")   # 다시 적재하면 결과가 달라진다
def find(q: str, k: int, method: str, strategy: str, embedder: str) -> list:
    s = _searcher(strategy, embedder)
    try:
        hits = s.search(q, method=method, k=int(k))
        return [{"chunk_id": h["chunk_id"], "doc_id": h["doc_id"], "title": h["title"], "status": h.get("status"),
                 "score": float(h["score"]), "text": h["text"]} for h in hits]
    finally:
        s.store.close()
        s.kg.close()


@action(params=["q"], outputs=["subgraph"], fresh_for="5s")
def graph(q: str) -> dict:
    s = _searcher("structure", "fake")
    try:
        ctx = s.graph_context(q)
        return {"seeds": ctx["seeds"], "nodes": [{"id": e["id"], "class": e["class"], "label": e["label"],
                                                  "path": e["path"]} for e in ctx["entities"]],
                "chunk_ids": ctx["chunk_ids"]}
    finally:
        s.store.close()
        s.kg.close()


def watch_corpus(interval: float = 5.0) -> threading.Thread:
    """문서 폴더가 바뀌면 invalidate("scan") → 다음 요청에서 scan과 ingest가 다시 돈다."""
    def snap():
        return {str(p): p.stat().st_mtime for p in CORPUS.rglob("*") if p.is_file()}

    def loop():
        last = snap()
        while True:
            time.sleep(interval)
            now = snap()
            if now != last:
                last = now
                invalidate("scan")
                print("[etl] 문서 폴더 변경 → invalidate(scan)", flush=True)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    start()
    watch_corpus()
    print(f"[etl] 문서 폴더 {CORPUS}", flush=True)
    while True:
        time.sleep(3600)
