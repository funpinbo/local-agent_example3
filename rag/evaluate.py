"""검색 평가: 골든 질문(rag/golden.yaml)마다 방식별 상위 k 조각에 정답 근거가 들어 있는지 잰다.

    python -m rag.evaluate --methods bm25,fts,pgvector,qdrant,hybrid,graph --k 5

근거 하나(gold 항목)는 "그 문서의 조각 하나에 구절이 모두 있음"으로 맞았다고 본다(조각 경계가 달라도 같은 기준).
  recall@k   질문마다 찾은 근거 비율의 평균
  hit@k      근거를 모두 찾은 질문 비율
  mrr        첫 근거가 나온 순위의 역수 평균
답이 없는 질문(none)은 따로: 상위 1개의 점수만 기록한다 (5(2)에서 "없다"고 답할 기준을 정하는 재료).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from rag.golden_check import norm

GOLDEN = Path(__file__).with_name("golden.yaml")


def found(item: dict, chunk: dict) -> bool:
    t = norm(chunk["text"])
    return any(a["doc"] == chunk["doc_id"] and all(norm(ph) in t for ph in a["all"]) for a in item["any"])


def evaluate(searcher, methods: list[str], k: int = 5, questions: list[dict] | None = None) -> dict:
    qs = questions or yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    out = {}
    for m in methods:
        rows, none_scores = [], []
        for q in qs:
            hits = searcher.search(q["q"], method=m, k=k)
            if not q["gold"]:
                none_scores.append(round(float(hits[0]["score"]), 4) if hits else None)
                continue
            got = [any(found(it, h) for h in hits) for it in q["gold"]]
            first = next((i + 1 for i, h in enumerate(hits) if any(found(it, h) for it in q["gold"])), None)
            rows.append({"id": q["id"], "type": q["type"], "recall": sum(got) / len(got), "hit": all(got),
                         "rr": 1 / first if first else 0.0, "top": [h["chunk_id"] for h in hits]})
        by_type = {}
        for r in rows:
            by_type.setdefault(r["type"], []).append(r["recall"])
        out[m] = {"recall": round(sum(r["recall"] for r in rows) / len(rows), 3),
                  "hit": round(sum(r["hit"] for r in rows) / len(rows), 3),
                  "mrr": round(sum(r["rr"] for r in rows) / len(rows), 3),
                  "by_type": {t: round(sum(v) / len(v), 3) for t, v in sorted(by_type.items())},
                  "missed": [r["id"] for r in rows if r["recall"] < 1], "none_top_score": none_scores,
                  "rows": rows}
    return out


def main() -> None:
    from etl import embed
    from etl.load_pg import DocsStore
    from kg.store import KG
    ap = argparse.ArgumentParser()
    ap.add_argument("--methods", default="bm25,fts,pgvector,hybrid,graph")
    ap.add_argument("--strategy", default="structure")
    ap.add_argument("--embedder", default="ollama")
    ap.add_argument("--qdrant")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--out")
    a = ap.parse_args()
    from rag.search import Searcher
    q = None
    if a.qdrant:
        from etl.load_qdrant import QdrantSink
        q = QdrantSink.connect(a.qdrant)
    s = Searcher(DocsStore(), embed.get(a.embedder), a.strategy, qdrant=q, kg=KG())
    res = evaluate(s, a.methods.split(","), a.k)
    for m, r in res.items():
        print(f"{m:9} recall@{a.k} {r['recall']:.3f}  hit {r['hit']:.3f}  mrr {r['mrr']:.3f}  놓친 질문 {r['missed']}")
    if a.out:
        Path(a.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
