"""L(oad) 1: Postgres docs 스키마 (문서·조각·임베딩)와 etl 스키마 (실행 기록·파일 상태).

    store = DocsStore(dsn, docs_schema="docs", etl_schema="etl")
    store.migrate()

한 문서를 다시 넣을 때는 그 문서의 조각을 지우고 새로 넣는다(조각 id가 순번이라 일부만 바꾸면 어긋난다).
임베딩은 글의 sha256으로 캐시해서, 내용이 같은 조각은 청킹 방식이 달라도·다시 실행해도 계산하지 않는다.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from etl.embed import text_key
from etl.model import Chunk, DocMeta, Parsed

DSN = os.getenv("ASSISTANT_DSN", "postgresql://assistant:assistant@127.0.0.1:15432/office")
MIG = Path(__file__).resolve().parents[1] / "infra" / "db" / "migrations"


def fts_tokens(text: str) -> str:
    """Postgres 'simple' 구성에 넣을 토큰: 낱말 + 한글 2-gram (4편 BM25와 같은 규칙)."""
    words = re.findall(r"[0-9A-Za-z가-힣\-\.]+", text.lower())
    grams = [w[i:i + 2] for w in words if re.search(r"[가-힣]", w) and len(w) > 1 for i in range(len(w) - 1)]
    return " ".join(words + grams)


def vec_literal(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


class DocsStore:
    def __init__(self, dsn: str = DSN, docs_schema: str = "docs", etl_schema: str = "etl"):
        from infra.groupware.db import check_schema
        self.dsn, self.docs, self.etl = dsn, check_schema(docs_schema), check_schema(etl_schema)
        self.conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=True,
                                    options=f"-c search_path={self.docs},{self.etl},public")

    def close(self):
        self.conn.close()

    @contextmanager
    def tx(self):
        with self.conn.transaction():
            yield self.conn

    def migrate(self, *, reset: bool = False) -> list[str]:
        from infra.groupware.db import migrate
        a = migrate(self.dsn, self.docs, reset=reset, migrations=MIG / "docs")
        b = migrate(self.dsn, self.etl, reset=reset, migrations=MIG / "etl")
        return a + b

    def drop(self):
        from infra.groupware.db import drop_schema
        self.conn.close()
        drop_schema(self.dsn, self.docs)
        drop_schema(self.dsn, self.etl)

    # ------------------------------------------------------------ 실행 기록
    def start_run(self, run_id: str, params: dict) -> None:
        self.conn.execute("INSERT INTO runs(run_id, params) VALUES(%s,%s)", (run_id, json.dumps(params, ensure_ascii=False)))

    def end_run(self, run_id: str, status: str, stats: dict, error: str | None = None) -> None:
        self.conn.execute("UPDATE runs SET ended_at=localtimestamp, status=%s, stats=%s, error=%s WHERE run_id=%s",
                          (status, json.dumps(stats, ensure_ascii=False, default=str), error, run_id))

    def event(self, run_id: str, step: str, message: str, *, path: str | None = None, level: str = "info",
              data: dict | None = None) -> None:
        self.conn.execute("INSERT INTO events(run_id,step,path,level,message,data) VALUES(%s,%s,%s,%s,%s,%s)",
                          (run_id, step, path, level, message,
                           json.dumps(data, ensure_ascii=False, default=str) if data else None))

    def file_states(self) -> dict[str, dict]:
        return {r["path"]: r for r in self.conn.execute("SELECT * FROM file_state")}

    def set_file_state(self, path: str, sha: str, doc_id: str | None, status: str, run_id: str, error: str | None = None):
        self.conn.execute(
            "INSERT INTO file_state(path,sha256,doc_id,status,error,run_id) VALUES(%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT (path) DO UPDATE SET sha256=EXCLUDED.sha256, doc_id=EXCLUDED.doc_id, status=EXCLUDED.status,"
            " error=EXCLUDED.error, run_id=EXCLUDED.run_id, updated_at=localtimestamp",
            (path, sha, doc_id, status, error, run_id))

    def save_snapshot(self, name: str, data: dict, run_id: str) -> None:
        self.conn.execute("INSERT INTO source_snapshot(name,data,run_id) VALUES(%s,%s,%s) ON CONFLICT (name)"
                          " DO UPDATE SET data=EXCLUDED.data, fetched_at=localtimestamp, run_id=EXCLUDED.run_id",
                          (name, json.dumps(data, ensure_ascii=False, default=str), run_id))

    def load_snapshot(self, name: str) -> tuple[dict, str] | None:
        r = self.conn.execute("SELECT data, fetched_at FROM source_snapshot WHERE name=%s", (name,)).fetchone()
        return (r["data"], str(r["fetched_at"])) if r else None

    # ------------------------------------------------------------ 문서·조각
    def upsert_document(self, p: Parsed, meta: DocMeta, chunks: list[Chunk], run_id: str) -> None:
        info = {"provenance": meta.provenance, "props": p.props, "removed": p.removed, "ocr": p.ocr,
                "warnings": p.warnings}
        with self.tx() as c:
            # 같은 경로가 다른 문서 번호로 들어와 있으면(대장이 바뀜) 먼저 지운다
            c.execute("DELETE FROM documents WHERE path=%s AND doc_id<>%s", (p.file.path, meta.doc_id))
            c.execute(
                "INSERT INTO documents(doc_id,path,title,type,team,owner,date,version,status,format,sha256,pages,meta,parsed,run_id)"
                " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " ON CONFLICT (doc_id) DO UPDATE SET path=EXCLUDED.path, title=EXCLUDED.title, type=EXCLUDED.type,"
                " team=EXCLUDED.team, owner=EXCLUDED.owner, date=EXCLUDED.date, version=EXCLUDED.version,"
                " status=EXCLUDED.status, format=EXCLUDED.format, sha256=EXCLUDED.sha256, pages=EXCLUDED.pages,"
                " meta=EXCLUDED.meta, parsed=EXCLUDED.parsed, run_id=EXCLUDED.run_id, updated_at=localtimestamp",
                (meta.doc_id, p.file.path, meta.title, meta.type, meta.team, meta.owner, meta.date, meta.version,
                 meta.status, p.file.format, p.file.sha256, p.file.pages, json.dumps(info, ensure_ascii=False, default=str),
                 json.dumps(p.to_dict(), ensure_ascii=False, default=str), run_id))
            c.execute("DELETE FROM chunks WHERE doc_id=%s", (meta.doc_id,))
            if chunks:
                c.cursor().executemany(
                    "INSERT INTO chunks(chunk_id,doc_id,strategy,seq,text,body,heading_path,pages,kind,text_sha,tokens)"
                    " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [(k.chunk_id, k.doc_id, k.strategy, k.seq, k.text, k.body, k.heading_path, k.pages, k.kind,
                      text_key(k.text), fts_tokens(k.text)) for k in chunks])

    def delete_document(self, path: str) -> str | None:
        row = self.conn.execute("DELETE FROM documents WHERE path=%s RETURNING doc_id", (path,)).fetchone()
        return row["doc_id"] if row else None

    def parsed_of(self, path: str) -> tuple[Parsed, dict] | None:
        r = self.conn.execute("SELECT doc_id, title, type, team, owner, date, version, status, meta, parsed"
                              " FROM documents WHERE path=%s", (path,)).fetchone()
        if not r:
            return None
        return Parsed.from_dict(r["parsed"]), r

    def set_status(self, doc_ids: list[str], status: str) -> None:
        self.conn.execute("UPDATE documents SET status=%s WHERE doc_id = ANY(%s)", (status, doc_ids))

    def chunks(self, strategy: str | None = None, doc_ids: list[str] | None = None) -> list[dict]:
        w, a = [], []
        if strategy:
            w.append("c.strategy=%s")
            a.append(strategy)
        if doc_ids is not None:
            w.append("c.doc_id = ANY(%s)")
            a.append(doc_ids)
        return self.conn.execute(
            "SELECT c.*, d.title, d.type, d.team, d.date, d.status FROM chunks c JOIN documents d USING (doc_id)"
            + (" WHERE " + " AND ".join(w) if w else "") + " ORDER BY c.doc_id, c.strategy, c.seq", a).fetchall()

    # ------------------------------------------------------------ 임베딩
    def missing_embeddings(self, model: str, strategy: str | None = None) -> list[dict]:
        return self.conn.execute(
            "SELECT DISTINCT ON (c.text_sha) c.text_sha, c.text FROM chunks c"
            " WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.text_sha=c.text_sha AND e.model=%s)"
            + (" AND c.strategy=%s" if strategy else ""), (model, strategy) if strategy else (model,)).fetchall()

    def put_embeddings(self, model: str, rows: list[tuple[str, list[float]]]) -> None:
        with self.tx() as c:
            c.cursor().executemany(
                "INSERT INTO embeddings(text_sha,model,embedding) VALUES(%s,%s,%s::public.vector) ON CONFLICT DO NOTHING",
                [(sha, model, vec_literal(v)) for sha, v in rows])

    def embeddings_for(self, model: str, text_shas: list[str]) -> dict[str, list[float]]:
        rows = self.conn.execute("SELECT text_sha, embedding::text AS v FROM embeddings WHERE model=%s AND text_sha = ANY(%s)",
                                 (model, text_shas)).fetchall()
        return {r["text_sha"]: json.loads(r["v"]) for r in rows}

    def stats(self) -> dict:
        r = self.conn.execute(
            "SELECT (SELECT count(*) FROM documents) docs, (SELECT count(*) FROM chunks) chunks,"
            " (SELECT count(*) FROM embeddings) embeddings").fetchone()
        r["chunks_by_strategy"] = {x["strategy"]: x["n"] for x in self.conn.execute(
            "SELECT strategy, count(*) n FROM chunks GROUP BY 1 ORDER BY 1")}
        return r
