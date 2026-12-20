"""검색 (5(2)): 적재한 조각을 여러 방식으로 찾는다. 모든 방식이 같은 모양(조각 dict + score)을 돌려준다.

    s = Searcher(store, embedder, strategy="structure", qdrant=sink, kg=kg)
    s.search("요청 로그 보관 기간", method="hybrid", k=5)

bm25     파이썬 BM25 (4편과 같은 토큰: 낱말 + 한글 2-gram)
fts      Postgres 전문 검색 ('simple' 구성 + 같은 토큰, ts_rank_cd)
pgvector Postgres pgvector 코사인 거리
qdrant   Qdrant 코사인 (같은 임베딩)
hybrid   bm25 + pgvector를 RRF로 합침 (k=60)
graph    질문 속 이름을 그래프 별칭으로 찾아 2단계 이웃 → 그 엣지들의 근거 조각 + hybrid 결과를 RRF
폐지된 판은 기본으로 뺀다 (include_retired=True로 넣는다).
"""

from __future__ import annotations

import math
import re
from collections import Counter

from etl.load_pg import fts_tokens, vec_literal

K1, B, RRF_K = 1.5, 0.75, 60


class Searcher:
    def __init__(self, store, embedder, strategy: str = "structure", qdrant=None, kg=None):
        self.store, self.emb, self.strategy, self.qsink, self.kg = store, embedder, strategy, qdrant, kg
        self._chunks = None
        self._bm25 = None
        self._qvecs: dict[str, list[float]] = {}     # 같은 질문을 방식마다 다시 임베딩하지 않는다

    # ------------------------------------------------------------ 공통
    def chunks(self) -> list[dict]:
        if self._chunks is None:
            self._chunks = self.store.chunks(self.strategy)
        return self._chunks

    def _filter(self, rows, include_retired):
        return [r for r in rows if include_retired or r.get("status") != "폐지"]

    def search(self, q: str, method: str = "hybrid", k: int = 5, include_retired: bool = False) -> list[dict]:
        fn = getattr(self, method)
        return fn(q, k, include_retired)

    # ------------------------------------------------------------ 키워드
    def bm25(self, q: str, k: int, include_retired: bool = False) -> list[dict]:
        rows = self.chunks()
        if self._bm25 is None:
            toks = [fts_tokens(r["text"]).split() for r in rows]
            df = Counter(t for ts in toks for t in set(ts))
            self._bm25 = (toks, [Counter(t) for t in toks], df, sum(map(len, toks)) / max(len(toks), 1))
        toks, tfs, df, avgdl = self._bm25
        n = len(rows)
        qt = set(fts_tokens(q).split())
        scored = []
        for i, tf in enumerate(tfs):
            s = 0.0
            for t in qt:
                if t in tf:
                    idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                    s += idf * tf[t] * (K1 + 1) / (tf[t] + K1 * (1 - B + B * len(toks[i]) / avgdl))
            if s > 0:
                scored.append((s, i))
        scored.sort(reverse=True)
        out = [{**rows[i], "score": round(s, 3)} for s, i in scored]
        return self._filter(out, include_retired)[:k]

    def fts(self, q: str, k: int, include_retired: bool = False) -> list[dict]:
        terms = [re.sub(r"[^0-9A-Za-z가-힣]", "", t) for t in fts_tokens(q).split()]
        terms = [t for t in dict.fromkeys(terms) if t]
        if not terms:
            return []
        query = " | ".join(terms)
        rows = self.store.conn.execute(
            "SELECT c.*, d.title, d.type, d.team, d.date, d.status, ts_rank_cd(c.tsv, to_tsquery('simple', %s)) AS score"
            " FROM chunks c JOIN documents d USING (doc_id) WHERE c.strategy=%s AND c.tsv @@ to_tsquery('simple', %s)"
            + ("" if include_retired else " AND d.status <> '폐지'") + " ORDER BY score DESC LIMIT %s",
            (query, self.strategy, query, k)).fetchall()
        return rows

    # ------------------------------------------------------------ 벡터
    def _qvec(self, q: str) -> list[float]:
        if q not in self._qvecs:
            self._qvecs[q] = self.emb([q])[0]
        return self._qvecs[q]

    def pgvector(self, q: str, k: int, include_retired: bool = False) -> list[dict]:
        v = vec_literal(self._qvec(q))
        return self.store.conn.execute(
            "SELECT c.*, d.title, d.type, d.team, d.date, d.status, 1 - (e.embedding OPERATOR(public.<=>) %s::public.vector) AS score"
            " FROM chunks c JOIN documents d USING (doc_id) JOIN embeddings e ON e.text_sha=c.text_sha AND e.model=%s"
            " WHERE c.strategy=%s" + ("" if include_retired else " AND d.status <> '폐지'")
            + " ORDER BY e.embedding OPERATOR(public.<=>) %s::public.vector LIMIT %s",
            (v, self.emb.name, self.strategy, v, k)).fetchall()

    def qdrant(self, q: str, k: int, include_retired: bool = False) -> list[dict]:
        if self.qsink is None:
            raise RuntimeError("Qdrant 연결이 없습니다")
        return self.qsink.search(self.strategy, self._qvec(q), k, exclude_status=None if include_retired else "폐지")

    # ------------------------------------------------------------ 합치기
    @staticmethod
    def rrf(*lists: list[dict], k: int = 5) -> list[dict]:
        score: dict[str, float] = {}
        rows: dict[str, dict] = {}
        for lst in lists:
            for rank, r in enumerate(lst):
                score[r["chunk_id"]] = score.get(r["chunk_id"], 0) + 1 / (RRF_K + rank + 1)
                rows.setdefault(r["chunk_id"], r)
        return [{**rows[c], "score": round(s, 4)} for c, s in sorted(score.items(), key=lambda x: -x[1])[:k]]

    def hybrid(self, q: str, k: int, include_retired: bool = False) -> list[dict]:
        return self.rrf(self.bm25(q, k * 4, include_retired), self.pgvector(q, k * 4, include_retired), k=k)

    # ------------------------------------------------------------ 그래프
    def graph_context(self, q: str, depth: int = 2, limit: int = 40) -> dict:
        """질문 속 이름(별칭) → 엔티티 → 이웃 → 이웃을 잇는 엣지의 근거 조각."""
        if self.kg is None:
            return {"entities": [], "chunks": []}
        aliases = self.kg.all("SELECT DISTINCT a.alias, a.norm, a.entity_id FROM alias a WHERE length(a.norm) >= 2")
        from etl.resolve import norm
        nq = norm(q)
        seeds = sorted({a["entity_id"] for a in aliases if a["norm"] in nq and len(a["norm"]) >= 3})
        ents, chunk_ids = [], []
        for s in seeds[:5]:
            for n in self.kg.neighborhood(s, depth)[:limit]:
                ents.append(n)
        ids = list({e["id"] for e in ents} | set(seeds))
        rows = self.kg.all(
            "SELECT DISTINCT v.chunk_id FROM edge e JOIN evidence v ON v.edge_id=e.id"
            " WHERE (e.src = ANY(%s) AND e.dst = ANY(%s)) AND v.chunk_id IS NOT NULL", (ids, ids))
        chunk_ids = [r["chunk_id"] for r in rows if r["chunk_id"].split(":")[1] == self.strategy]
        return {"seeds": seeds, "entities": ents, "chunk_ids": chunk_ids}

    def graph(self, q: str, k: int, include_retired: bool = False) -> list[dict]:
        ctx = self.graph_context(q)
        by_id = {r["chunk_id"]: r for r in self.chunks()}
        g = self._filter([by_id[c] for c in ctx["chunk_ids"] if c in by_id], include_retired)
        g = sorted(g, key=lambda r: -len(set(fts_tokens(q).split()) & set(fts_tokens(r["text"]).split())))
        return self.rrf(self.hybrid(q, k * 2, include_retired), g[: k * 2], k=k)
