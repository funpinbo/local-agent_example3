"""사내 문서 MCP 서버 (5편). ETL이 적재한 문서 조각과 지식 그래프를 비서에게 도구로 내준다.

    .\\.venv\\Scripts\\python.exe -m chat_ui.mcp_servers.docs        # http://127.0.0.1:8302/mcp

4편의 그룹웨어 MCP 서버와 같은 모양이다. 비서(chat_ui/agent/servers.yaml의 docs)가 붙으면
비서 코드 안의 옛 문서 검색(doc_search, md 6개 + BM25)은 빠지고 이 서버의 도구 세 개가 대신 들어간다.

    search_docs  질문과 가까운 조각 찾기 (기본: 고정 길이 조각 + 키워드·의미 합치기. 5(3) 평가에서 고른 조합)
    read_doc     문서 하나의 정보와 목차, 또는 조각 하나의 원문과 앞뒤 조각
    doc_graph    이름으로 지식 그래프의 대상을 찾아 이어진 것들과 근거 조각

모든 결과에는 ref가 붙는다: 문서번호#조각 (예: POL-SEC#f12). f=fixed, s=structure, m=semantic.
비서는 답의 근거로 이 ref를 달고, 비서 쪽 코드(assistant.check_citations)가 그 ref가 실제 도구 결과에 있었는지 확인한다.

읽기 전용이다. 비서 계정(assistant)으로 docs·kg 스키마만 읽는다. 그룹웨어 데이터는 여기서 읽지 않는다.
환경 변수: DOCS_STRATEGY(fixed) DOCS_METHOD(hybrid) DOCS_EMBEDDER(ollama) DOCS_SCHEMA(docs) KG_SCHEMA(kg) DOCS_MCP_KEY(선택)
"""

from __future__ import annotations

import json
import os
import re
import threading

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
LETTER = {"fixed": "f", "structure": "s", "semantic": "m"}
STRATEGY = {v: k for k, v in LETTER.items()}
REF = re.compile(r"^(?P<doc>[^#\s]+?)(?:#(?P<s>[fsm])(?P<n>\d+))?$")
MAX_TEXT = 700

server = MCPServer(
    "office-docs", version="0.1.0",
    instructions="놀러가자 사내 문서(규정·운영 문서·회의록·장애 보고서·품의서·견적·신청서)와 지식 그래프. "
                 "결과의 ref(POL-SEC#f12 등)를 근거 표시에 쓴다.",
)

_lock = threading.RLock()
_state: dict = {}


# ---------------------------------------------------------------- 저장소 (처음 부를 때 한 번 연다)

def configure(*, docs_schema: str | None = None, etl_schema: str | None = None, kg_schema: str | None = None,
              embedder=None, strategy: str | None = None, method: str | None = None) -> None:
    """테스트·스크립트용: 스키마·임베더를 바꿔 끼운다. 다음 호출 때 새로 연다."""
    with _lock:
        close()
        _state["cfg"] = {"docs_schema": docs_schema, "etl_schema": etl_schema, "kg_schema": kg_schema,
                         "embedder": embedder, "strategy": strategy, "method": method}


def close() -> None:
    with _lock:
        for k in ("store", "kg"):
            if k in _state:
                try:
                    _state[k].close()
                except Exception:  # noqa: BLE001
                    pass
        cfg = _state.get("cfg")
        _state.clear()
        if cfg:
            _state["cfg"] = cfg


def _last_run(store) -> str | None:
    r = store.conn.execute("SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
    return r["run_id"] if r else None


def _open() -> dict:
    """저장소를 열어 둔다. 그 사이 ETL이 다시 돌았으면(마지막 실행 번호가 바뀌면) 조각 목록·색인을 새로 읽는다."""
    with _lock:
        if "searcher" in _state:
            try:
                if _last_run(_state["store"]) == _state["run"]:
                    return _state
            except Exception:  # noqa: BLE001  (스키마를 지우고 다시 만든 경우 등)
                pass
            close()
        from etl import embed
        from etl.load_pg import DocsStore
        from kg.store import KG
        from rag.search import Searcher
        cfg = _state.get("cfg") or {}
        store = DocsStore(docs_schema=cfg.get("docs_schema") or os.getenv("DOCS_SCHEMA", "docs"),
                          etl_schema=cfg.get("etl_schema") or os.getenv("ETL_SCHEMA", "etl"))
        kg = KG(schema=cfg.get("kg_schema") or os.getenv("KG_SCHEMA", "kg"))
        emb = cfg.get("embedder") or embed.get(os.getenv("DOCS_EMBEDDER", "ollama"))
        strategy = cfg.get("strategy") or os.getenv("DOCS_STRATEGY", "fixed")
        _state.update(store=store, kg=kg, strategy=strategy, method=cfg.get("method") or os.getenv("DOCS_METHOD", "hybrid"),
                      searcher=Searcher(store, emb, strategy, kg=kg), run=_last_run(store))
        return _state


def ref_of(chunk_id: str) -> str:
    """POL-SEC:structure:008 → POL-SEC#s8"""
    doc, strategy, seq = chunk_id.rsplit(":", 2)
    return f"{doc}#{LETTER[strategy]}{int(seq)}"


def chunk_id_of(ref: str) -> tuple[str, str | None]:
    """POL-SEC#s8 → (POL-SEC, POL-SEC:structure:008).  POL-SEC → (POL-SEC, None)"""
    m = REF.match(ref.strip().strip("[]"))
    if not m:
        raise ToolError(f"'{ref}'은(는) 문서 번호(POL-SEC)나 조각 ref(POL-SEC#f12) 모양이 아닙니다.")
    doc = m["doc"]
    return doc, (f"{doc}:{STRATEGY[m['s']]}:{int(m['n']):03d}" if m["s"] else None)


def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)


def _row(c: dict, full: bool = False) -> dict:
    body = c.get("body") or c.get("text") or ""
    return {"ref": ref_of(c["chunk_id"]), "doc": c["doc_id"], "title": c.get("title"), "type": c.get("type"),
            "date": str(c["date"]) if c.get("date") else None,
            **({"status": c["status"]} if c.get("status") and c["status"] != "유효" else {}),
            "section": " > ".join(c.get("heading_path") or []) or None,
            "text": body if full or len(body) <= MAX_TEXT else body[:MAX_TEXT] + " …(이어짐: read_doc)"}


def _doc(st: dict, doc_id: str) -> dict | None:
    return st["store"].conn.execute(
        "SELECT doc_id, title, type, team, owner, date, version, status, format, pages FROM documents WHERE doc_id=%s",
        (doc_id,)).fetchone()


# ---------------------------------------------------------------- 도구

@server.tool(annotations=READ)
def search_docs(query: str, k: int = 5, type: str = "", team: str = "", include_obsolete: bool = False) -> str:
    """사내 문서에서 query와 가까운 조각을 찾는다. type=규정·지침·운영문서·회의록·장애보고서·품의서·견적·보고서·신청서 등(비우면 전체),
    team=관리 팀. 폐지된 옛 판은 기본으로 뺀다. 결과의 ref를 답의 근거로 [POL-SEC#f12]처럼 단다."""
    with _lock:
        st = _open()
        k = max(1, min(int(k), 10))
        wide = 200 if (type or team) else k        # 조건이 있으면 넓게 찾은 뒤 거른다 (문서가 수만 개면 검색 쪽 조건으로 옮길 자리)
        try:
            hits = st["searcher"].search(query, method=st["method"], k=wide, include_retired=bool(include_obsolete))
        except Exception as e:  # noqa: BLE001  (임베딩 서버가 꺼져 있으면 키워드 검색으로)
            hits = st["searcher"].search(query, method="bm25", k=wide, include_retired=bool(include_obsolete))
            st["degraded"] = f"{type_name(e)}: {e}"[:200]
        if type:
            hits = [h for h in hits if type.replace(" ", "") in (h.get("type") or "").replace(" ", "")]
        if team:
            hits = [h for h in hits if team in (h.get("team") or "")]
        out = {"count": len(hits[:k]), "results": [_row(h) for h in hits[:k]]}
        if st.get("degraded"):
            out["note"] = "의미 검색을 쓸 수 없어 키워드 검색만 했다"
        if not hits:
            out["note"] = "찾은 조각이 없다. 다른 낱말로 다시 찾거나 조건(type, team)을 빼 본다."
        return _j(out)


def type_name(e: Exception) -> str:
    return e.__class__.__name__


@server.tool(annotations=READ)
def read_doc(ref: str) -> str:
    """문서 번호(POL-SEC)를 주면 문서 정보와 목차를, 조각 ref(POL-SEC#f12)를 주면 그 조각의 원문과 앞뒤 조각을 준다."""
    with _lock:
        st = _open()
        doc_id, chunk_id = chunk_id_of(ref)
        d = _doc(st, doc_id)
        if d is None:
            raise ToolError(f"문서 '{doc_id}'이(가) 없습니다. search_docs로 찾아보세요.")
        info = {k: (str(v) if v is not None else None) for k, v in d.items()}
        try:
            latest = st["kg"].latest_version(f"doc:{doc_id}")
            if latest and latest != f"doc:{doc_id}":
                info["superseded_by"] = latest.split(":", 1)[1]
        except Exception:  # noqa: BLE001
            pass
        if chunk_id is None:
            rows = st["store"].chunks(st["strategy"], [doc_id])
            return _j({"document": info, "parts": [
                {"ref": ref_of(c["chunk_id"]), "section": " > ".join(c.get("heading_path") or []) or None,
                 "starts": (c.get("body") or "")[:60]} for c in rows]})
        strategy = chunk_id.split(":")[1]
        rows = st["store"].chunks(strategy, [doc_id])
        i = next((n for n, c in enumerate(rows) if c["chunk_id"] == chunk_id), None)
        if i is None:
            raise ToolError(f"조각 '{ref}'이(가) 없습니다. read_doc('{doc_id}')로 목차를 보세요.")
        return _j({"document": info, "part": _row(rows[i], full=True),
                   "previous": ref_of(rows[i - 1]["chunk_id"]) if i else None,
                   "next": ref_of(rows[i + 1]["chunk_id"]) if i + 1 < len(rows) else None})


@server.tool(annotations=READ)
def doc_graph(name: str, relation: str = "") -> str:
    """사람·팀·문서 번호·장애·서버·회의 이름으로 지식 그래프의 대상을 찾아, 그것과 이어진 것들을 근거와 함께 준다.
    예: doc_graph("2호기") → 2호기에 영향을 준 장애들, doc_graph("OPS-03") → 대체한 새 판·다루는 장애.
    relation을 주면 그 관계만(예: affects, supersedes, approvalOf, decidedIn)."""
    with _lock:
        st = _open()
        kg = st["kg"]
        found = kg.resolve(name)
        if not found:
            from etl.resolve import norm
            n = norm(name)
            found = kg.all("SELECT DISTINCT e.id, e.class, e.label FROM alias a JOIN entity e ON e.id=a.entity_id"
                           " WHERE length(a.norm) >= 2 AND (a.norm LIKE %s OR %s LIKE '%%' || a.norm || '%%')"
                           " ORDER BY e.id LIMIT 5", (f"%{n}%", n)) if len(n) >= 2 else []
        if not found:
            raise ToolError(f"'{name}'에 해당하는 대상이 그래프에 없습니다. search_docs로 문서에서 찾아보세요.")
        out = []
        for ent in found[:3]:
            rows = kg.all(
                "SELECT e.src, e.prop, e.dst, e.extractor, s.label AS src_label, d.label AS dst_label,"
                " (SELECT v.chunk_id FROM evidence v WHERE v.edge_id=e.id AND v.chunk_id IS NOT NULL LIMIT 1) AS chunk_id,"
                " (SELECT v.source FROM evidence v WHERE v.edge_id=e.id LIMIT 1) AS source"
                " FROM edge e JOIN entity s ON s.id=e.src JOIN entity d ON d.id=e.dst"
                " WHERE (e.src=%s OR e.dst=%s)" + (" AND e.prop=%s" if relation else "") + " ORDER BY e.prop, e.src, e.dst LIMIT 40",
                (ent["id"], ent["id"], relation) if relation else (ent["id"], ent["id"]))
            links = []
            for r in rows:
                outgoing = r["src"] == ent["id"]
                other, label = (r["dst"], r["dst_label"]) if outgoing else (r["src"], r["src_label"])
                links.append({"relation": r["prop"], "direction": "→" if outgoing else "←", "other": other, "label": label,
                              "ref": ref_of(r["chunk_id"]) if r["chunk_id"] else (r["source"] or None),
                              **({"by": "모델 추정"} if str(r["extractor"]).startswith("llm") else {})})
            item = {"id": ent["id"], "class": ent["class"], "label": ent["label"], "links": links}
            if ent["id"].startswith("doc:"):
                latest = kg.latest_version(ent["id"])
                if latest != ent["id"]:
                    item["latest_version"] = latest
            out.append(item)
        return _j({"count": len(out), "entities": out})


# ---------------------------------------------------------------- HTTP 앱

def app(key: str | None = None):
    """Streamable HTTP 앱. DOCS_MCP_KEY가 있으면 Authorization: Bearer <key>가 없는 요청을 401로 막는다(없으면 확인 없이)."""
    from starlette.responses import JSONResponse

    inner = server.streamable_http_app(stateless_http=True)
    key = key if key is not None else os.getenv("DOCS_MCP_KEY", "")

    async def asgi(scope, receive, send):
        if scope["type"] == "http" and key:
            auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
            if auth != f"Bearer {key}":
                await JSONResponse({"error": "서비스 키가 없거나 틀립니다"}, status_code=401)(scope, receive, send)
                return
        await inner(scope, receive, send)
    asgi.inner = inner
    return asgi
