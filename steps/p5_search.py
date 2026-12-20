r"""5편 (3) 실습: 같은 골든 질문 49개로 청킹 방식과 검색 방법을 견준다. 적재(steps\p5_etl.py)가 끝난 DB를 읽기만 한다.

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_search.py              # 청킹 3 × 검색 6, 종류별, pgvector·Qdrant 속도, 예시 질문
    .\.venv\Scripts\python.exe steps\p5_search.py --llm        # + KANANA 리랭킹·쿼리 재작성 (질문마다 모델 호출, 몇 분)
    .\.venv\Scripts\python.exe steps\p5_search.py --show q07,q22

재는 것 (rag/evaluate.py와 같다)
    recall@5  질문마다 찾아야 할 근거 중 상위 5개 조각에 들어온 비율의 평균
    hit@5     근거를 모두 찾은 질문의 비율
    MRR       첫 근거가 나온 순위의 역수 평균 (1에 가까울수록 위에 나온다)

결과: blog/logs/p5_search_<시각>.json · .md
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

METHODS = ["bm25", "fts", "pgvector", "qdrant", "hybrid", "graph"]
TYPE_KO = {"fact": "문장", "table": "표", "xlsx": "엑셀", "scan": "스캔본", "version": "최신판", "confusable": "비슷한 문서",
           "paraphrase": "다른 낱말", "multi": "근거 여러 개", "relation": "관계"}


class WithRetired:
    """폐지된 판을 빼지 않고 찾는 Searcher 껍데기 (메타데이터 조건이 없을 때를 재려고)."""

    def __init__(self, s):
        self.s = s

    def search(self, q, method="hybrid", k=5):
        return self.s.search(q, method=method, k=k, include_retired=True)


def brief(rows: dict) -> dict:
    return {m: {k: v for k, v in r.items() if k != "rows"} for m, r in rows.items()}


def latency(sr, questions: list[str], repeat: int = 3) -> dict:
    """질문 벡터는 미리 만들어 두고(캐시), 벡터 검색 한 번에 걸리는 시간만 잰다. 질문마다 중앙값 → 전체 평균(ms)."""
    for q in questions:
        sr._qvec(q)
    out = {}
    for m in ("pgvector", "qdrant"):
        if m == "qdrant" and sr.qsink is None:
            continue
        per_q = []
        for q in questions:
            ts = []
            for _ in range(repeat):
                t0 = time.perf_counter()
                sr.search(q, method=m, k=5)
                ts.append((time.perf_counter() - t0) * 1000)
            per_q.append(statistics.median(ts))
        out[m] = {"mean_ms": round(statistics.mean(per_q), 2), "max_ms": round(max(per_q), 2)}
    return out


def showcase(sr, q: dict, methods=("bm25", "pgvector", "hybrid"), k: int = 3) -> dict:
    from rag.evaluate import found
    out = {"id": q["id"], "q": q["q"], "type": q["type"], "answer": q.get("answer"), "methods": {}}
    for m in methods:
        hits = sr.search(q["q"], method=m, k=k)
        out["methods"][m] = [{"chunk": h["chunk_id"], "title": h.get("title"), "section": " > ".join(h.get("heading_path") or []),
                              "gold": any(found(it, h) for it in q["gold"]),
                              "text": (h.get("body") or h.get("text") or "")[:90].replace("\n", " ")} for h in hits]
    return out


def pick_examples(res: dict, questions: list[dict]) -> list[str]:
    """예시로 볼 질문: 키워드만 맞힌 것, 의미만 맞힌 것, 합쳐도 못 찾은 것을 하나씩."""
    row = {m: {r["id"]: r for r in res[m]["rows"]} for m in ("bm25", "pgvector", "hybrid")}
    ids = [q["id"] for q in questions if q["gold"]]
    only_kw = [i for i in ids if row["bm25"][i]["hit"] and not row["pgvector"][i]["hit"]]
    only_vec = [i for i in ids if row["pgvector"][i]["hit"] and not row["bm25"][i]["hit"]]
    neither = [i for i in ids if not row["hybrid"][i]["hit"]]
    return [x[0] for x in (only_kw, only_vec, neither) if x]


def summary(o: dict) -> str:
    L = ["# 5편 검색 비교", "", f"- 임베딩 {o['env']['embedder']}, 질문 {o['env']['questions']}개(답 없는 질문 {o['env']['none']}개 제외하고 평가), k=5", ""]
    L += ["## 청킹 × 검색 방법 (recall@5 / MRR)", "", "| 청킹 | 조각 수 | " + " | ".join(o["methods"]) + " |",
          "| --- | --- | " + " | ".join("---" for _ in o["methods"]) + " |"]
    for s, res in o["matrix"].items():
        L.append(f"| {s} | {o['chunks'][s]} | " + " | ".join(f"{res[m]['recall']:.3f} / {res[m]['mrr']:.2f}" for m in o["methods"]) + " |")
    L += ["", f"## 질문 종류별 recall@5 ({o['best']['strategy']}, 질문 수)", "",
          "| 종류 | 수 | bm25 | pgvector | hybrid |", "| --- | --- | --- | --- | --- |"]
    bt = o["by_type"]
    for t, n in o["type_counts"].items():
        L.append(f"| {TYPE_KO.get(t, t)} | {n} | " + " | ".join(f"{bt[m].get(t, 0):.2f}" for m in ("bm25", "pgvector", "hybrid")) + " |")
    if o.get("latency"):
        L += ["", "## 벡터 검색 한 번에 걸린 시간 (질문 벡터는 미리 계산, ms)", "", "| 청킹 | pgvector 평균 | Qdrant 평균 | 상위 5개가 같은 질문 |",
              "| --- | --- | --- | --- |"]
        for s, v in o["latency"].items():
            L.append(f"| {s} | {v.get('pgvector', {}).get('mean_ms', '-')} | {v.get('qdrant', {}).get('mean_ms', '-')} | {v.get('same_top5', '-')} |")
    if o.get("embed_time"):
        e = o["embed_time"]
        L += ["", f"- 질문 임베딩: {e['calls']}번 호출에 {e['seconds']}초 (한 번에 {e['ms_each']}ms)"]
    if o.get("retired"):
        r = o["retired"]
        L += ["", "## 폐지된 판을 거르지 않으면 (최신판 질문, hybrid)", "",
              f"- 거를 때 recall@5 {r['filtered']}, 거르지 않을 때 {r['unfiltered']} — 옛 판 조각이 상위 5개에 들어온 질문: {', '.join(r['old_in_top']) or '없음'}"]
    if o.get("llm"):
        L += ["", f"## KANANA 리랭킹·쿼리 재작성 ({o['best']['strategy']})", "", "| 방법 | recall@5 | hit@5 | MRR | 놓친 질문 |", "| --- | --- | --- | --- | --- |"]
        for m, x in o["llm"]["results"].items():
            L.append(f"| {m} | {x['recall']} | {x['hit']} | {x['mrr']} | {', '.join(x['missed'][:12])} |")
        L.append(f"\n- 모델 호출 {o['llm']['calls']}번, {o['llm']['seconds']}초 (실패 {o['llm']['failed']}번)")
        for q, alts in list(o["llm"]["rewrites"].items())[:4]:
            L.append(f"- 재작성 예: {q} → {' / '.join(alts[1:]) or '(없음)'}")
    L += ["", "## 예시 질문 (상위 3개, ✔ = 정답 근거)", ""]
    for ex in o["examples"]:
        L.append(f"**{ex['id']} [{TYPE_KO.get(ex['type'], ex['type'])}] {ex['q']}** (답: {ex.get('answer')})")
        for m, hits in ex["methods"].items():
            L.append(f"- {m}: " + " | ".join(f"{'✔' if h['gold'] else '✘'} {h['chunk']}" for h in hits))
        L.append("")
    n = o["none"]
    L += ["## 답이 없는 질문의 1등 점수 (pgvector 코사인)", "",
          f"- 답 없는 질문: {n['none_scores']}", f"- 답 있는 질문의 1등 점수: 최저 {n['answerable_min']}, 중앙값 {n['answerable_median']}"]
    return "\n".join(L) + "\n"


def console(o: dict) -> str:
    """화면용: 표 두세 개만."""
    text = summary(o)
    return text.split("\n## 예시 질문")[0].rstrip() + "\n\n(예시 질문과 전체 결과는 blog/logs의 md)\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategies", default="structure,fixed,semantic")
    ap.add_argument("--embedder", default="ollama")
    ap.add_argument("--qdrant", default=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"))
    ap.add_argument("--llm", action="store_true", help="KANANA 리랭킹·쿼리 재작성도 잰다")
    ap.add_argument("--show", help="예시로 볼 질문 id (쉼표). 없으면 자동으로 고른다")
    ap.add_argument("--brief", action="store_true", help="화면에는 표만")
    a = ap.parse_args()
    import logging
    for n in ("httpx", "httpcore"):
        logging.getLogger(n).setLevel(logging.WARNING)
    import yaml

    from etl import embed
    from etl.load_pg import DocsStore
    from kg.store import KG
    from rag.evaluate import GOLDEN, evaluate
    from rag.search import Searcher
    from steps.p5_etl import ensure_qdrant, say

    questions = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    answerable = [q for q in questions if q["gold"]]
    emb = embed.get(a.embedder)
    store, kg = DocsStore(), KG()
    qsink = None
    if a.qdrant and ensure_qdrant(a.qdrant):
        from etl.load_qdrant import QdrantSink
        qsink = QdrantSink.connect(a.qdrant)
    loaded = {r["strategy"]: r["n"] for r in store.conn.execute("SELECT strategy, count(*) n FROM chunks GROUP BY 1").fetchall()}
    strategies = [s for s in a.strategies.split(",") if s in loaded]
    if not strategies:
        sys.exit("적재된 조각이 없습니다. 먼저 steps\\p5_etl.py를 돌리세요.")
    methods = [m for m in METHODS if m != "qdrant" or qsink is not None]

    out = {"env": {"embedder": emb.name, "questions": len(questions), "none": len(questions) - len(answerable)},
           "methods": methods, "chunks": {s: loaded[s] for s in strategies}, "matrix": {}, "latency": {}, "seconds": {}}
    full, searchers = {}, {}
    for s in strategies:
        sr = Searcher(store, emb, s, qdrant=qsink, kg=kg)
        searchers[s] = sr
        t0 = time.perf_counter()
        full[s] = evaluate(sr, methods, 5, questions)
        out["seconds"][s] = round(time.perf_counter() - t0, 1)
        out["matrix"][s] = brief(full[s])
        say(f"{s}: " + ", ".join(f"{m} {full[s][m]['recall']:.3f}" for m in methods) + f"  ({out['seconds'][s]}초)")
        lat = latency(sr, [q["q"] for q in answerable])
        if "qdrant" in methods:
            same = sum(r1["top"] == r2["top"] for r1, r2 in zip(full[s]["pgvector"]["rows"], full[s]["qdrant"]["rows"]))
            lat["same_top5"] = f"{same}/{len(answerable)}"
        out["latency"][s] = lat
    if hasattr(emb, "calls") and emb.calls:
        out["embed_time"] = {"calls": emb.calls, "seconds": round(emb.seconds, 1), "ms_each": round(emb.seconds / emb.calls * 1000)}

    best = max(strategies, key=lambda s: (full[s]["hybrid"]["recall"], full[s]["hybrid"]["mrr"]))
    out["best"] = {"strategy": best, "method": "hybrid", "recall": full[best]["hybrid"]["recall"]}
    out["by_type"] = {m: full[best][m]["by_type"] for m in ("bm25", "pgvector", "hybrid")}
    counts: dict[str, int] = {}
    for q in answerable:
        counts[q["type"]] = counts.get(q["type"], 0) + 1
    out["type_counts"] = counts

    # 폐지된 판을 거르지 않으면
    vq = [q for q in questions if q["type"] == "version"]
    if vq:
        f = evaluate(searchers[best], ["hybrid"], 5, vq)["hybrid"]
        u = evaluate(WithRetired(searchers[best]), ["hybrid"], 5, vq)["hybrid"]
        retired = {r["doc_id"] for r in store.conn.execute("SELECT doc_id FROM documents WHERE status='폐지'").fetchall()}
        old = [r["id"] for r in u["rows"] if any(c.split(":")[0] in retired for c in r["top"])]
        out["retired"] = {"filtered": f["recall"], "unfiltered": u["recall"], "old_in_top": old, "retired_docs": sorted(retired)}

    # 답 없는 질문
    sr = searchers[best]
    top1 = lambda q: round(float(sr.search(q, "pgvector", 1)[0]["score"]), 3)  # noqa: E731
    ans_scores = [top1(q["q"]) for q in answerable]
    out["none"] = {"none_scores": {q["id"]: top1(q["q"]) for q in questions if not q["gold"]},
                   "answerable_min": min(ans_scores), "answerable_median": round(statistics.median(ans_scores), 3)}

    # 예시 질문
    ids = a.show.split(",") if a.show else pick_examples(full[best], questions)
    byid = {q["id"]: q for q in questions}
    out["examples"] = [showcase(sr, byid[i]) for i in ids if i in byid and byid[i]["gold"]]

    if a.llm:
        from rag.rerank import LLMReranker, Pipeline
        rr = LLMReranker()
        pipe = Pipeline(sr, rr)
        say(f"KANANA 리랭킹·쿼리 재작성 ({best}, 질문 {len(answerable)}개 × 3가지)")
        res = evaluate(pipe, ["hybrid", "rerank", "rewrite", "rewrite+rerank"], 5, questions)
        out["llm"] = {"results": brief(res), "calls": rr.calls, "seconds": round(rr.seconds, 1), "failed": rr.failed,
                      "rewrites": pipe.rewrites, "rows": {m: res[m]["rows"] for m in res}}

    out["rows"] = {s: {m: full[s][m]["rows"] for m in methods} for s in strategies}
    stamp = time.strftime("%Y%m%d_%H%M%S")
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"p5_search_{stamp}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (logs / f"p5_search_{stamp}.md").write_text(summary(out), encoding="utf-8")
    say("남김:", f"p5_search_{stamp}.json", f"p5_search_{stamp}.md")
    print(console(out) if a.brief else summary(out))


if __name__ == "__main__":
    main()
