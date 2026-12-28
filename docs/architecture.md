# 구조

3편에서는 Agent·도구·그룹웨어 호출이 한 파이썬 프로세스 안의 함수 호출이었다. 4편은 각자 떠 있는 서버들이 서로 부른다.

```mermaid
flowchart LR
    subgraph Browser["브라우저 (React)"]
        GWUI["그룹웨어 화면"]
        PANEL["비서 패널"]
    end
    GW["그룹웨어 :8100<br/>REST API + 웹 화면"]
    AS["업무 비서 :8200<br/>Tool Calling 층 · MCP 호스트 · Skill"]
    OLL["Ollama :11434<br/>KANANA 1.5 8B Q8_0"]
    GWMCP["그룹웨어 MCP :8301<br/>(직접 만든 서버)"]
    EXT["기성 MCP 서버<br/>time · filesystem · notion (stdio)"]
    PG[("PostgreSQL :15432<br/>groupware · agent · docs")]
    MSDF["MSDF<br/>문서 검색 (3편)"]

    GWUI -- REST --> GW
    PANEL -- "POST + SSE (CORS)" --> AS
    AS -- "/api/generate raw" --> OLL
    AS -- "MCP JSON-RPC / HTTP" --> GWMCP
    AS -- "MCP JSON-RPC / stdio" --> EXT
    AS -- "문서 검색" --> MSDF
    GWMCP -- "REST (X-User)" --> GW
    GW --> PG
    AS -- "실행 기록" --> PG
```

## 서비스와 포트

| 서비스 | 포트 | 실행 명령 | 역할 |
|---|---|---|---|
| PostgreSQL + pgvector | 15432 | `docker compose -f infra/docker-compose.yml up -d` | 그룹웨어 데이터, 비서 실행 기록 |
| Adminer | 8081 | (위와 함께) | DB 관리 화면 |
| Qdrant | 6333 | (위와 함께) | 5편 벡터 DB (pgvector와 비교용). 대시보드 `/dashboard` |
| Ollama | 11434 | `ollama serve` | 모델 서빙 |
| 그룹웨어 | 8100 | `uvicorn infra.groupware.app:app --port 8100` | 메일·일정·결재 API, React 화면(`web/dist`) |
| 업무 비서 | 8200 | `uvicorn chat_ui.server:app --port 8200` | 비서 패널이 부르는 서버, 3편 챗봇(`/chat`) |
| 그룹웨어 MCP | 8301 | `python -m chat_ui.mcp_servers.groupware` | 그룹웨어 도구 10개를 MCP로 |
| 사내 문서 MCP | 8302 | `python -m chat_ui.mcp_servers.docs` | 5편: 문서 검색·읽기·지식 그래프 도구 3개를 MCP로 (읽기 전용) |
| 웹 개발 서버 | 5173 | `cd web; npm run dev` | (개발할 때만) `/api`를 8100으로 넘긴다 |

PostgreSQL 포트가 15432인 것은 이 실습 PC의 5432~5434를 다른 PostgreSQL이 쓰고 있어서다. 바꾸려면 `infra/docker-compose.yml`과 `GROUPWARE_DSN`/`AGENT_DSN`을 같이 바꾼다.

## 통신 경로

| 번호 | 경로 | 방식 | 전달 내용 | 관련 글 |
|---|---|---|---|---|
| ① | 브라우저 → 비서 | HTTP POST, 진행은 SSE(또는 폴링) | 질문, 실행 과정, 승인 | 4편 4장 |
| ② | 비서 → 모델 | Ollama `/api/generate`, raw 모드 | 우리가 렌더링한 프롬프트 글자 → 모델이 쓴 글자 | 4편 1장 |
| ③ | 비서 → 기성 MCP 서버 | MCP, stdio(자식 프로세스) | `tools/list`, `tools/call` | 4편 2장 |
| ④ | 비서 → 그룹웨어 MCP | MCP, Streamable HTTP + 서비스 키 + 사용자 `_meta` | 그룹웨어 도구 | 4편 3장 |
| ⑤ | 그룹웨어 MCP → 그룹웨어 | REST, `X-User` | 실제 데이터 | 4편 3장 |
| ⑥ | 그룹웨어 → (구독자) | `outbox_events` + `NOTIFY`, webhook | 변경 이벤트 | 4편 4장 |
| ⑦ | 비서 → 사내 문서 MCP | MCP, Streamable HTTP | 문서 조각·그래프 (`docs`·`kg` 스키마, 질문 임베딩은 Ollama bge-m3) | 5편 |
| ⑧ | ETL → 그룹웨어 | REST | 사람·일정·결재 (그래프의 원천, OCR 교정 사전) | 5편 |

비서는 그룹웨어 DB를 직접 읽지 않는다. DB 계정을 나눠 두었다(`assistant` 계정은 `groupware` 스키마 권한이 없다). 그룹웨어 데이터는 MCP 서버 → REST를 거친다.

## 폴더

```
chat_ui/                 업무 비서 서버
  server.py              API·SSE (FastAPI)
  runner.py              실행(작업) 관리, 3편 실습 목록, 업무 비서 실행
  agent/
    toolcall.py          Tool Calling 층
    assistant.py         업무 비서 (도구 구성, 시스템 프롬프트)
    mcp_host.py          MCP 호스트
    servers.yaml         붙일 MCP 서버 목록
    skills.py            Skill 불러오기
    runlog.py            실행 기록 → PostgreSQL agent 스키마
    memory.py            대화와 기억 저장, 기억 고르기 (5편)
    context.py           토큰 한도에 맞춰 고르기, 대화 요약 (5편)
  mcp_servers/groupware/ 그룹웨어 MCP 서버
  mcp_servers/docs/      사내 문서 MCP 서버 (5편)
  skills/                Skill 파일 (SKILL.md)
  static/chat.html       3편 챗봇 화면
web/                     React 화면 (그룹웨어 + 비서 패널)
infra/
  docker-compose.yml     PostgreSQL + pgvector, Qdrant, Adminer
  db/                    DB 계정 초기화, 마이그레이션 SQL
  groupware/             그룹웨어 서버, 샘플 데이터
  msdf/                  MSDF DAG·서비스 (3편 데이터 준비, 5편 doc_etl·doc_find·graph_ctx)
common/                  3편 공용 코드 (LLM 연결, 도구, 보고서 저장 …)
s1_single … s4_graph/    3편 실습 (Single → Workflow → Multi → Graph)
steps/                   4편 실습 스크립트·시나리오, 5편 적재·평가(p5_etl.py)
corpus/                  5편 사내 문서 39개 (md·docx·xlsx·PDF·스캔 PDF), 문서 대장, 만드는 스크립트
corpus_src/             5편 문서의 원본 md (frontmatter에 정답 메타데이터)
etl/                     5편 ETL: 추출·OCR·정리·메타데이터·청킹·그래프 추출·임베딩·적재·품질 검사
kg/                      5편 온톨로지(ontology.yaml), 그래프 저장·질의, 정답 그래프, OWL·SHACL 내보내기
rag/                     5편 검색(bm25·fts·pgvector·qdrant·hybrid·graph)과 골든 질문 평가
serving/                 Ollama Modelfile, KANANA chat template
tools/                   모델 도구 호출 확인
tests/                   pytest (가짜 모델, GPU 없이)
```
