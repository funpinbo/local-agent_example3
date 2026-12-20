"""검색 뒤에 한 번 더 (5(3)): 후보를 모델에게 다시 줄 세우게 하는 리랭킹, 질문을 다른 말로 바꿔 여러 번 찾는 쿼리 재작성.

전용 리랭커 모델(bge-reranker 등)을 새로 올리지 않고, 이미 떠 있는 KANANA에게 맡겨 본다.
모델이 느리고 틀릴 수 있으므로 "쓰면 좋아지는가"를 골든 질문으로 재서 정한다(steps/p5_search.py).

    rr = LLMReranker()                      # generate=가짜 함수를 주면 모델 없이 시험할 수 있다
    hits = rr.rerank(q, searcher.search(q, "hybrid", k=15), k=5)
    qs = rr.rewrite(q)                      # [원래 질문, 다른 표현 1, 다른 표현 2]
    hits = multi_query(searcher, qs, k=5)
"""

from __future__ import annotations

import json

from rag.search import Searcher

RERANK_PROMPT = """질문에 답하는 데 필요한 문서 조각을 고른다.

질문: {q}

후보 조각:
{cands}

질문의 답이 들어 있을 가능성이 높은 순서대로 후보 번호를 {k}개 고른다. 관련이 없는 후보는 넣지 않는다.
JSON만 쓴다: {{"order": [번호, 번호, ...]}}"""

REWRITE_PROMPT = """사내 문서 검색에 쓸 검색어를 만든다. 아래 질문과 뜻은 같지만 낱말이 다른 검색어를 2개 쓴다.
- 회사 문서에 쓰였을 법한 낱말로 바꾼다(예: "서버가 죽었다" → "서버 중단 장애").
- 질문에 없는 사실을 더하지 않는다.

질문: {q}

JSON만 쓴다: {{"queries": ["검색어 1", "검색어 2"]}}"""

ORDER_SCHEMA = {"type": "object", "required": ["order"],
                "properties": {"order": {"type": "array", "items": {"type": "integer"}}}}
QUERIES_SCHEMA = {"type": "object", "required": ["queries"],
                  "properties": {"queries": {"type": "array", "items": {"type": "string"}}}}


class LLMReranker:
    name = "llm:kanana"

    def __init__(self, generate=None, model: str | None = None, snippet: int = 300):
        """generate(prompt, schema) → JSON 글. 없으면 Ollama /api/chat (format=schema)."""
        self.generate = generate or self._ollama
        self.model, self.snippet = model, snippet
        self._client = None
        self.calls, self.seconds, self.failed = 0, 0.0, 0

    def _ollama(self, prompt: str, schema: dict) -> str:
        import time

        import httpx

        from common import config
        if self._client is None:
            self._client = httpx.Client(timeout=600)
        t0 = time.perf_counter()
        r = self._client.post(f"{config.OLLAMA_BASE_URL}/api/chat", json={
            "model": self.model or config.LLM_MODEL, "stream": False, "format": schema,
            "messages": [{"role": "user", "content": prompt}],
            "options": {"temperature": 0, "num_ctx": config.LLM_NUM_CTX, "num_predict": 256}})
        r.raise_for_status()
        self.calls += 1
        self.seconds += time.perf_counter() - t0
        return r.json()["message"]["content"]

    def rerank(self, q: str, hits: list[dict], k: int = 5) -> list[dict]:
        """후보를 모델이 고른 순서로. 모델이 빼먹은 후보는 원래 순서대로 뒤에 붙인다(모델이 틀려도 후보를 잃지 않게)."""
        if not hits:
            return []
        cands = "\n".join(
            f"[{i + 1}] {h.get('title') or h['doc_id']}"
            + (f" > {' > '.join(h['heading_path'])}" if h.get("heading_path") else "")
            + f": {(h.get('body') or h.get('text') or '')[:self.snippet].replace(chr(10), ' ')}"
            for i, h in enumerate(hits))
        try:
            order = json.loads(self.generate(RERANK_PROMPT.format(q=q, cands=cands, k=k), ORDER_SCHEMA)).get("order", [])
        except Exception:  # noqa: BLE001  (JSON이 아니거나 모델 호출 실패 → 원래 순서)
            self.failed += 1
            order = []
        picked, seen = [], set()
        for n in order:
            if isinstance(n, int) and 1 <= n <= len(hits) and n not in seen:
                seen.add(n)
                picked.append(hits[n - 1])
        rest = [h for i, h in enumerate(hits) if i + 1 not in seen]
        return (picked + rest)[:k]

    def rewrite(self, q: str, n: int = 2) -> list[str]:
        """[원래 질문] + 다른 표현 n개. 실패하면 원래 질문만."""
        try:
            qs = json.loads(self.generate(REWRITE_PROMPT.format(q=q), QUERIES_SCHEMA)).get("queries", [])
        except Exception:  # noqa: BLE001
            self.failed += 1
            qs = []
        out = [q]
        for x in qs:
            if isinstance(x, str) and x.strip() and x.strip() not in out:
                out.append(x.strip())
        return out[: n + 1]


def multi_query(searcher: Searcher, queries: list[str], method: str = "hybrid", k: int = 5,
                include_retired: bool = False) -> list[dict]:
    """질문 여러 개로 각각 찾아 RRF로 합친다."""
    return Searcher.rrf(*[searcher.search(q, method=method, k=k * 2, include_retired=include_retired) for q in queries], k=k)


class Pipeline:
    """Searcher처럼 search(q, method, k)를 가진 껍데기: 재작성 → 검색 → 리랭킹을 한 방식처럼 평가할 수 있게 한다."""

    def __init__(self, searcher: Searcher, reranker: LLMReranker, base: str = "hybrid", pool: int = 15):
        self.s, self.rr, self.base, self.pool = searcher, reranker, base, pool
        self.rewrites: dict[str, list[str]] = {}

    def search(self, q: str, method: str = "rerank", k: int = 5, include_retired: bool = False) -> list[dict]:
        if method == "rerank":
            return self.rr.rerank(q, self.s.search(q, self.base, self.pool, include_retired), k)
        if method in ("rewrite", "rewrite+rerank"):
            if q not in self.rewrites:
                self.rewrites[q] = self.rr.rewrite(q)
            if method == "rewrite":
                return multi_query(self.s, self.rewrites[q], self.base, k, include_retired)
            return self.rr.rerank(q, multi_query(self.s, self.rewrites[q], self.base, self.pool, include_retired), k)
        return self.s.search(q, method, k, include_retired)
