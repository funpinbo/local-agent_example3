# local-agent example 3

블로그 「내 컴퓨터로 AGENT 개발하기」 5편의 예시 코드입니다. 4편([example 2](https://github.com/funpinbo/local-agent_example2))에서 만든 업무 비서가 사내 문서를 검색하고 이전 대화를 기억해 답할 수 있도록 문서 적재, 검색, 지식 그래프, 기억, 컨텍스트 관리 코드를 더했습니다.

4편의 비서는 마크다운 문서 6개에서 자료를 찾았습니다. 5편에서는 md, docx, xlsx, PDF, 스캔 PDF로 된 문서 39개를 읽어 PostgreSQL과 Qdrant, 지식 그래프에 저장하고, 비서가 MCP 서버를 통해 이 문서를 검색합니다. 검색 방법은 같은 질문 49개로 비교할 수 있습니다.

```
corpus/ (문서 39개) ─┐                       ┌─ docs 스키마: 문서·조각·임베딩(pgvector)
그룹웨어 API ───────┼─ ETL (etl/) ──────────┼─ Qdrant :6333 (같은 임베딩, 비교용)
                    │  읽기·OCR·정리·메타데이터  ├─ kg 스키마: 온톨로지 + 엔티티·엣지·근거
                    │  청킹·임베딩·그래프 추출   └─ etl 스키마: 실행 기록·파일 상태(증분)
                    │
브라우저(그룹웨어 화면 + 비서 패널)                 사내 문서 MCP :8302 ── docs · kg 스키마 (읽기 전용)
   │ REST            │ POST + SSE                    ▲ search_docs · read_doc · doc_graph
   ▼                 ▼                               │
그룹웨어 :8100    업무 비서 :8200 ── MCP(HTTP) ──────┴── 그룹웨어 MCP :8301 ── REST ──▶ 그룹웨어
                     │  ├─ MCP(stdio) ── time · filesystem · notion
                     │  └─ Ollama :11434 (KANANA 1.5 8B, bge-m3)
                     ▼
                  PostgreSQL :15432 (pgvector) — groupware · agent · docs · kg · etl 스키마
```

답변은 KANANA 1.5 8B Instruct(Q8_0), 임베딩은 bge-m3를 사용하며 둘 다 Ollama로 로컬에서 실행합니다. 실습 PC의 GPU는 RTX 5060 Ti 16GB입니다.

## 코드 구성

| 글 | 내용 | 코드 | 실습 스크립트 |
|---|---|---|---|
| 5(1) | 문서 39개 적재 | `etl/pipeline.py` | `steps/p5_etl.py` |
| 5(1) | 증분 적재, 품질 검사 | `etl/pipeline.py` `etl/dq.py` | `steps/p5_ops.py` |
| 5(2) | 파일 형식별 추출, OCR, 메타데이터, 청킹 | `etl/extract.py` `etl/ocr.py` `etl/clean.py` `etl/metadata.py` `etl/chunk.py` | `steps/p5_ocr.py` |
| 5(3) | 임베딩, 검색, 리랭킹 | `etl/embed.py` `rag/` | `steps/p5_search.py` |
| 5(4) | 온톨로지, 지식 그래프, 관계 추출 | `kg/` `etl/kg_extract.py` `etl/llm_extract.py` `etl/resolve.py` | `steps/p5_graph.py` |
| 5(5) | 대화 저장, 기억 선택, 검색, 수정, 삭제 | `chat_ui/agent/memory.py` | `steps/p5_memory.py` |
| 5(6) | 토큰 한도, 우선순위, 대화 요약, 도구 결과 축소 | `chat_ui/agent/context.py` | `steps/p5_context.py` |
| 추가 | 업무 비서의 사내 문서 검색 | `chat_ui/mcp_servers/docs/` | `steps/p5_scenarios.py` |

`corpus/`에는 AI로 만든 가상 회사 "놀러가자"의 문서 39개가 있습니다. 문서에 나오는 사람, 일정, 결재는 4편 그룹웨어의 데이터와 이어집니다. 검색이 어려운 경우를 확인할 수 있도록 비슷한 장애 보고서, 이전 버전과 새 버전, 두 쪽에 걸친 표, 스캔본을 넣었습니다. 문서 목록은 [corpus/README.md](corpus/README.md)에 있습니다.

적재와 검색 결과는 미리 만들어 둔 정답과 비교합니다. 문서 정보는 `corpus/manifest.yaml`, 검색 질문 49개는 `rag/golden.yaml`, 그래프의 관계는 `kg/gold.yaml`에 있습니다.

지식 그래프는 별도의 그래프 DB 없이 PostgreSQL 테이블에 저장합니다. `kg/ontology.yaml`에 클래스 29개와 관계 32개를 정의했고, 정의에 맞지 않는 관계는 DB 트리거가 거부합니다. 여러 단계로 이어진 관계는 재귀 CTE로 조회합니다.

사내 문서 MCP 서버를 연결하면 비서는 4편의 문서 검색 대신 `search_docs`, `read_doc`, `doc_graph` 도구를 사용합니다. 비서가 답에 적은 근거 번호는 도구가 돌려준 결과에 있는 번호인지 코드로 확인합니다.

## 빠른 시작 (Windows, PowerShell)

Python 3.12, Node 22, Docker, Ollama, OCR 엔진(Tesseract 또는 PaddleOCR)이 필요하고, 모델 실행에는 16GB GPU를 사용했습니다. 설치 방법은 [docs/setup.md](docs/setup.md)에 있습니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
cd web; npm install; npm run build; cd ..
copy .env.example .env            # GROUPWARE_MCP_KEY 채우기 (NOTION_TOKEN은 선택)

docker compose -f infra/docker-compose.yml up -d          # PostgreSQL(pgvector) · Qdrant · Adminer
.\.venv\Scripts\python.exe -m infra.groupware.seed        # 그룹웨어 샘플 데이터
ollama create kanana-1.5-8b-q8 -f serving\Modelfile.q8    # GGUF 만드는 법: docs/serving.md
```

아래 스크립트로 문서를 적재합니다. 필요한 패키지나 bge-m3가 없으면 내려받고, Qdrant가 꺼져 있으면 실행합니다.

```powershell
$env:PYTHONIOENCODING="utf-8"
.\.venv\Scripts\python.exe steps\p5_etl.py              # 처음부터 적재 + 그래프·검색 평가
.\.venv\Scripts\python.exe steps\p5_etl.py --no-reset   # 바뀐 파일만 다시 적재
```

서버 네 개를 각각 다른 창에서 실행한 뒤 http://127.0.0.1:8100 을 엽니다. 로그인 대신 오른쪽 위에서 사용자를 고르고, 비서 패널에 "요청 로그는 며칠 동안 보관해? 근거 규정도 알려 줘"처럼 질문할 수 있습니다.

```powershell
.\.venv\Scripts\python.exe -m uvicorn infra.groupware.app:app --port 8100
.\.venv\Scripts\python.exe -m uvicorn chat_ui.server:app --port 8200
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.groupware     # :8301
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.docs          # :8302 사내 문서
```

실습 스크립트의 옵션과 준비할 것은 [docs/testing.md](docs/testing.md#5편)에 있습니다.

```powershell
.\.venv\Scripts\python.exe steps\p5_ocr.py              # OCR 엔진 비교
.\.venv\Scripts\python.exe steps\p5_search.py --llm     # 청킹과 검색 방법 비교, 리랭킹, 쿼리 재작성
.\.venv\Scripts\python.exe steps\p5_graph.py            # KANANA로 관계를 추출해 그래프에 추가
.\.venv\Scripts\python.exe steps\p5_memory.py           # 대화와 기억 저장, 검색, 수정, 삭제
.\.venv\Scripts\python.exe steps\p5_context.py          # 토큰 한도에 맞춘 컨텍스트 구성
.\.venv\Scripts\python.exe steps\p5_ops.py              # 문서를 수정하고 삭제한 뒤 다시 적재
.\.venv\Scripts\python.exe steps\p5_scenarios.py --all  # 비서에게 질문
```

실행 결과는 `blog/logs/`에 저장되며, 이 폴더는 저장소에 올리지 않습니다.

테스트는 가짜 모델과 가짜 임베더를 사용하므로 GPU 없이 실행할 수 있습니다. PostgreSQL은 켜져 있어야 합니다.

```powershell
.\.venv\Scripts\python.exe -m pytest
```

OCR 테스트는 Tesseract와 한국어 데이터가 설치되어 있을 때만 실행됩니다.

## 실행 결과

2026-12-14에 RTX 5060 Ti, bge-m3, Tesseract로 실행한 결과입니다.

| 항목 | 결과 |
|---|---|
| 문서 | 39개 |
| 조각 | 313개 (제목 기준 122개, 고정 길이 57개, 의미 기준 134개) |
| 처음 적재한 시간 | 약 3분 |
| 바뀐 파일 없이 다시 적재한 시간 | 3초 |
| 그래프 정밀도, 재현율 (규칙 추출) | 0.98, 0.95 |
| 검색 recall@5 (고정 길이 조각, 하이브리드 검색) | 0.915 |

비교한 청킹과 검색 방법 가운데 고정 길이 조각과 하이브리드 검색을 함께 쓴 경우의 recall@5가 가장 높았습니다. 그래프 추출 규칙은 이 문서 39개를 보면서 만들었기 때문에 다른 문서에서는 결과가 달라질 수 있습니다.

## 4편 코드

그룹웨어(메일, 일정, 결재), MCP 호스트, 그룹웨어 MCP 서버, Skill은 4편의 코드를 사용합니다. 업무 비서 서버, Tool Calling, 단계 계획은 4편의 코드에 기억과 컨텍스트 관리 기능을 더했습니다. 비서 패널의 ⚙에서 "장별 상태"를 바꾸면 4편의 1, 2, 3, 5장 구성과 5편 구성을 비교할 수 있습니다.

## 문서

| 문서 | 내용 |
|---|---|
| [docs/architecture.md](docs/architecture.md) | 서비스, 포트, 통신 경로, 폴더 |
| [docs/setup.md](docs/setup.md) | 설치, 5편 준비, 환경 변수, 문제 해결 |
| [docs/etl.md](docs/etl.md) | 형식별 추출, OCR, 청킹, 증분 적재, 품질 검사, 검색 평가, MSDF DAG |
| [docs/ontology.md](docs/ontology.md) | 클래스, 관계, 제약, DB 트리거, 재귀 CTE, OWL, SHACL |
| [docs/mcp.md](docs/mcp.md) | MCP 호스트, 그룹웨어 MCP 서버, 사내 문서 MCP 서버 |
| [docs/assistant.md](docs/assistant.md) | 업무 비서 API, SSE, 장별 상태, 근거 번호 확인 |
| [docs/memory.md](docs/memory.md) | 대화와 기억 저장, 토큰 한도, 대화 요약 |
| [docs/database.md](docs/database.md) | DB 스키마, 계정, 조회 예 |
| [docs/testing.md](docs/testing.md) | pytest, 실습 스크립트 |
| [corpus/README.md](corpus/README.md) | 사내 문서 39개 |
| [docs/serving.md](docs/serving.md) | KANANA 양자화, Ollama 등록 |
| [docs/groupware.md](docs/groupware.md) | 그룹웨어 REST API, 화면, 변경 이벤트 |
| [docs/tool-calling.md](docs/tool-calling.md) | 템플릿, 파서, 실행 루프, 쓰기 승인 |
| [docs/skills.md](docs/skills.md) | Skill 파일 형식 |
| [docs/part3.md](docs/part3.md) | 3편 실습 코드 |

## 참고

- 메일, 일정, 결재, 사내 문서는 모두 AI로 만든 가상 데이터입니다.
- 인증은 실습용으로 단순하게 만들었으므로 외부에 공개하지 마세요. 그룹웨어는 `X-User` 헤더로, 그룹웨어 MCP는 서비스 키와 요청 `_meta`로 사용자를 구분하고, 사내 문서 MCP는 사용자를 구분하지 않습니다. DB 비밀번호도 로컬 실습용이며, 포트는 127.0.0.1에만 열립니다.
- 이전 예시 코드는 [example 1](https://github.com/funpinbo/local-agent_example1)(3편)과 [example 2](https://github.com/funpinbo/local-agent_example2)(4편)에 있습니다.
- 데이터 엔진 MSDF: https://github.com/funpinbo/MSDF
- 블로그: https://blog.jimmy-home.com
