"""5편: 사내 문서 MCP 서버(검색·읽기·그래프)와 비서 연결, 근거 번호 확인. 가짜 임베더·가짜 모델, GPU 없이.

PostgreSQL이 떠 있어야 한다. 문서 39개를 임시 스키마에 한 번 적재하고(OCR 없이) 그 위에서 도구를 부른다.
"""

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from chat_ui.agent import assistant, toolcall
from chat_ui.mcp_servers.docs import server as docs_mcp
from etl.embed import FakeEmbedder
from etl.pipeline import Config, run
from etl.sources import fetch_groupware
from infra.groupware import db as gw_db
from infra.groupware.app import create_app
from infra.groupware.seed import seed


def _call(name, args):
    async def go():
        async with Client(docs_mcp.server) as c:          # 같은 프로세스 안에서 붙는다
            return await c.call_tool(name, args)
    return asyncio.run(go())


def _json(name, args):
    r = _call(name, args)
    assert not r.is_error, r.content[0].text
    return json.loads(r.content[0].text)


@pytest.fixture(scope="module")
def loaded():
    gw_schema = f"gw_test_{uuid.uuid4().hex[:10]}"
    seed(gw_db.DSN, gw_schema)
    with TestClient(create_app(schema=gw_schema, notify_async=False)) as c:
        groupware = fetch_groupware(client=c)
    tag = uuid.uuid4().hex[:8]
    cfg = Config(groupware=groupware, embedder="fake", ocr=None,
                 docs_schema=f"docs_test_{tag}", etl_schema=f"etl_test_{tag}", kg_schema=f"kg_test_{tag}")
    run(cfg)
    docs_mcp.configure(docs_schema=cfg.docs_schema, etl_schema=cfg.etl_schema, kg_schema=cfg.kg_schema,
                       embedder=FakeEmbedder(), strategy="fixed", method="hybrid")
    yield cfg
    docs_mcp.configure()
    from etl.load_pg import DocsStore
    from kg.store import KG
    DocsStore(docs_schema=cfg.docs_schema, etl_schema=cfg.etl_schema).drop()
    KG(schema=cfg.kg_schema).drop()
    gw_db.drop_schema(gw_db.DSN, gw_schema)


def test_ref_roundtrip():
    assert docs_mcp.ref_of("POL-SEC:structure:008") == "POL-SEC#s8"
    assert docs_mcp.chunk_id_of("POL-SEC#s8") == ("POL-SEC", "POL-SEC:structure:008")
    assert docs_mcp.chunk_id_of("[OPS-03v2#f0]") == ("OPS-03v2", "OPS-03v2:fixed:000")
    assert docs_mcp.chunk_id_of("PUR-1014P") == ("PUR-1014P", None)


def test_search_gives_refs_and_skips_obsolete(loaded):
    r = _json("search_docs", {"query": "요청 로그 보관 기간 30일 60일", "k": 5})
    assert r["count"] == 5 and all(x["ref"].split("#")[1][0] == "f" for x in r["results"])
    assert any(x["doc"] == "POL-SEC" for x in r["results"])                      # PDF 규정이 이제 검색된다
    r = _json("search_docs", {"query": "메모리 부족 OOM 대응 gpu-memory-utilization", "k": 8})
    assert "OPS-03" not in {x["doc"] for x in r["results"]}                      # 폐지된 1판은 빠진다
    r = _json("search_docs", {"query": "메모리 부족 OOM 대응 gpu-memory-utilization", "k": 8, "include_obsolete": True})
    assert any(x["doc"] == "OPS-03" and x["status"] == "폐지" for x in r["results"])
    r = _json("search_docs", {"query": "GPU 서버 견적", "type": "견적", "k": 3})
    assert r["results"] and all(x["type"] == "견적" for x in r["results"])


def test_read_doc_outline_part_and_latest(loaded):
    d = _json("read_doc", {"ref": "POL-SEC"})
    assert d["document"]["title"] == "정보보안 규정" and d["document"]["format"] == "pdf" and len(d["parts"]) >= 5
    part = _json("read_doc", {"ref": d["parts"][1]["ref"]})
    assert part["part"]["text"] and part["previous"] == d["parts"][0]["ref"] and part["next"] == d["parts"][2]["ref"]
    assert _json("read_doc", {"ref": "OPS-03"})["document"]["superseded_by"] == "OPS-03v2"
    r = _call("read_doc", {"ref": "NOPE-1"})
    assert r.is_error and "없습니다" in r.content[0].text


def test_doc_graph_links_carry_evidence(loaded):
    g = _json("doc_graph", {"name": "2호기", "relation": "affects"})
    ent = g["entities"][0]
    assert ent["id"] == "server:2호기"
    hit = next(x for x in ent["links"] if x["other"] == "incident:INC-1008")
    assert hit["direction"] == "←" and hit["ref"] == "INC-1008#s0"                # 근거 조각까지 이어진다
    ops = _json("doc_graph", {"name": "OPS-03"})["entities"][0]
    assert ops["latest_version"] == "doc:OPS-03v2"
    assert _call("doc_graph", {"name": "없는이름없는이름"}).is_error


def test_http_app_key_is_optional():
    with TestClient(docs_mcp.app(key="")) as c:
        assert c.post("/mcp", json={}).status_code != 401
    with TestClient(docs_mcp.app(key="k1")) as c:
        assert c.post("/mcp", json={}).status_code == 401
        assert c.post("/mcp", json={}, headers={"Authorization": "Bearer k1"}).status_code != 401


class _Host:
    def __init__(self, tools_):
        self._t = tools_

    def tools(self):
        return self._t


def _mcp_tool(name, source):
    return toolcall.Tool(name, "설명", {"type": "object", "properties": {}}, lambda **k: "{}", False, source)


def test_assistant_swaps_old_doc_search_for_docs_server():
    names = {t.name for t in assistant.tools(None)}
    assert "doc_search" in names
    host = _Host([_mcp_tool("search_docs", "mcp:docs"), _mcp_tool("read_doc", "mcp:docs"), _mcp_tool("doc_graph", "mcp:docs")])
    names = {t.name for t in assistant.tools(host)}
    assert "doc_search" not in names and {"search_docs", "read_doc", "doc_graph"} <= names
    names = {t.name for t in assistant.tools(host, exclude_servers={"docs"})}       # 4편 장별 상태
    assert "doc_search" in names and "search_docs" not in names


def test_citations_are_checked_against_tool_results():
    events = [{"type": "tool", "name": "search_docs", "ok": True,
               "content": json.dumps({"results": [{"ref": "POL-SEC#f12", "text": "요청 로그 30일"}]}, ensure_ascii=False)},
              {"type": "tool", "name": "find_approvals", "ok": True, "content": '{"approvals": [{"ref": "approval:4"}]}'}]
    ans = "요청 로그는 기본 30일 보관입니다 [POL-SEC#f12]. 90일 신청은 반려됐습니다 [approval:4]. 예외는 60일까지입니다 [POL-SEC#f99]."
    r = assistant.check_citations(ans, events)
    assert r["known"] == ["POL-SEC#f12", "approval:4"] and r["unknown"] == ["POL-SEC#f99"]
    out, _ = assistant.guard_citations(ans, events)
    assert "[POL-SEC#f99]" in out.split("⚠ 확인")[1]
    out, r = assistant.guard_citations("오늘은 [참고] 일정이 없습니다.", events)                # 근거 모양이 아닌 대괄호
    assert r["cited"] == [] and "⚠" not in out
    hist = [{"user": "q", "assistant": "a", "actions": ['read_mail {"mail_id": 12} → {"ref": "mail:12"}']}]
    assert assistant.check_citations("앞에서 본 메일입니다 [mail:12].", [], hist)["unknown"] == []


# ---------------------------------------------------------------- 비서 패널까지 (HTTP로 붙여서)
@pytest.fixture()
def docs_mcp_http(loaded):
    import socket
    import threading
    import time

    import uvicorn
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(docs_mcp.app(key=""), host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    th.join(5)


def test_panel_uses_docs_server_and_flags_made_up_citation(docs_mcp_http, tmp_path):
    import textwrap

    from chat_ui import runner
    from chat_ui.agent import mcp_host
    from chat_ui.server import create
    from tests.test_chat_ui import wait

    cfg = tmp_path / "servers.yaml"
    cfg.write_text(textwrap.dedent(f"""
        servers:
          docs:
            transport: http
            url: {docs_mcp_http}
            read_only: true
    """), encoding="utf-8")
    host = mcp_host.McpHost(cfg, env={}, connect_timeout=30)
    runner.set_mcp_host(host)
    seen = {}
    try:
        with TestClient(create(connect_msdf=False)) as c:
            runner.set_raw_llm(toolcall.ScriptedRaw([
                '<function=search_docs>{"query": "요청 로그 보관 기간 30일"}</function>',
                "요청 로그는 기본 30일 보관입니다 [POL-SEC#f99]."]))            # 도구 결과에 없는 번호를 근거로 단다
            job = c.post("/chat/api/run", json={"key": "assistant", "text": "요청 로그는 며칠 보관해?", "stage": "p5",
                                                "skills": "off", "planner": "off"}).json()
            v = wait(c, job["id"])
            assert v["status"] == "done", v["error"]
            seen["p5"] = next(e for e in v["events"] if e["type"] == "tools")["sources"]
            tool = next(e for e in v["events"] if e["type"] == "tool")
            assert tool["name"] == "search_docs" and tool["ok"] and '"ref": "' in tool["content"]
            assert "⚠ 확인" in v["result"]["final_answer"] and "[POL-SEC#f99]" in v["result"]["final_answer"]
            cites = next(e for e in v["events"] if e["type"] == "state" and e["node"] == "citations")["state"]
            assert cites["도구 결과에 없는 번호"] == ["POL-SEC#f99"]

            runner.set_raw_llm(toolcall.ScriptedRaw(["끝"]))                    # 4편 5장 상태: 문서 서버 없이
            job = c.post("/chat/api/run", json={"key": "assistant", "text": "?", "stage": "5"}).json()
            seen["5"] = next(e for e in wait(c, job["id"])["events"] if e["type"] == "tools")["sources"]
    finally:
        runner.set_raw_llm(None)
        host.close()
    assert "mcp:docs" in set(seen["p5"].values()) and "doc_search" not in seen["p5"]
    assert "mcp:docs" not in set(seen["5"].values()) and "doc_search" in seen["5"]
