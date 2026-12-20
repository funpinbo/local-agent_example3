"""L(oad) 2: Qdrant. 같은 조각·같은 임베딩을 Postgres(pgvector)와 Qdrant 양쪽에 넣고 검색을 비교한다(5(2)).

    q = QdrantSink.connect("http://127.0.0.1:6333")   # PC: docker compose의 qdrant
    q = QdrantSink.connect(":memory:")                # 테스트·클라우드 작업 공간 (qdrant-client 로컬 모드)

컬렉션은 청킹 방식마다 하나 (docs_structure, docs_fixed, ...). 점 id는 조각 id로 만든 UUID5라서 다시 넣어도 같은 점을 덮는다.
문서가 바뀌면 그 문서의 점을 payload 필터(doc_id)로 지우고 새로 넣는다. 폐지된 판은 status payload만 바꾼다.
"""

from __future__ import annotations

import uuid

NS = uuid.UUID("5f0c7e2a-7a33-4d44-9a55-0d3c1c5e5a10")


def point_id(chunk_id: str) -> str:
    return str(uuid.uuid5(NS, chunk_id))


class QdrantSink:
    def __init__(self, client, prefix: str = "docs"):
        self.c, self.prefix = client, prefix

    @classmethod
    def connect(cls, where: str, prefix: str = "docs") -> "QdrantSink":
        from qdrant_client import QdrantClient
        if where == ":memory:":
            return cls(QdrantClient(location=":memory:"), prefix)
        if where.startswith("http"):
            return cls(QdrantClient(url=where), prefix)
        return cls(QdrantClient(path=where), prefix)

    def collection(self, strategy: str) -> str:
        return f"{self.prefix}_{strategy}"

    def ensure(self, strategy: str, dim: int = 1024) -> None:
        from qdrant_client.models import Distance, PayloadSchemaType, VectorParams
        name = self.collection(strategy)
        if not self.c.collection_exists(name):
            self.c.create_collection(name, vectors_config=VectorParams(size=dim, distance=Distance.COSINE))
            for f in ("doc_id", "type", "team", "status"):
                self.c.create_payload_index(name, f, PayloadSchemaType.KEYWORD)

    def delete_docs(self, strategy: str, doc_ids: list[str]) -> None:
        from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchAny
        if not doc_ids or not self.c.collection_exists(self.collection(strategy)):
            return
        self.c.delete(self.collection(strategy), points_selector=FilterSelector(
            filter=Filter(must=[FieldCondition(key="doc_id", match=MatchAny(any=doc_ids))])))

    def upsert(self, strategy: str, chunks: list[dict], vectors: dict[str, list[float]]) -> int:
        from qdrant_client.models import PointStruct
        self.ensure(strategy)
        pts = [PointStruct(id=point_id(c["chunk_id"]), vector=vectors[c["text_sha"]],
                           payload={"chunk_id": c["chunk_id"], "doc_id": c["doc_id"], "title": c["title"],
                                    "type": c["type"], "team": c["team"], "status": c["status"],
                                    "date": str(c["date"]) if c["date"] else None, "text": c["text"]})
               for c in chunks if c["text_sha"] in vectors]
        for i in range(0, len(pts), 128):
            self.c.upsert(self.collection(strategy), points=pts[i:i + 128])
        return len(pts)

    def set_status(self, strategy: str, doc_ids: list[str], status: str) -> None:
        from qdrant_client.models import FieldCondition, Filter, MatchAny
        if doc_ids and self.c.collection_exists(self.collection(strategy)):
            self.c.set_payload(self.collection(strategy), payload={"status": status},
                               points=Filter(must=[FieldCondition(key="doc_id", match=MatchAny(any=doc_ids))]))

    def count(self, strategy: str) -> int:
        name = self.collection(strategy)
        return self.c.count(name, exact=True).count if self.c.collection_exists(name) else 0

    def search(self, strategy: str, vector: list[float], k: int = 5, exclude_status: str | None = None) -> list[dict]:
        from qdrant_client.models import FieldCondition, Filter, MatchValue
        flt = Filter(must_not=[FieldCondition(key="status", match=MatchValue(value=exclude_status))]) if exclude_status else None
        res = self.c.query_points(self.collection(strategy), query=vector, limit=k, query_filter=flt, with_payload=True)
        return [{**p.payload, "score": p.score} for p in res.points]
