# local-agent example 3 — 사내 문서를 읽고 찾는 업무 비서

블로그 「내 컴퓨터로 AGENT 개발하기」 5편의 예시 코드입니다. 4편([example 2](https://github.com/funpinbo/local-agent_example2))에서 만든 업무 비서에 **데이터**를 붙였습니다.

4편의 비서가 찾던 사내 문서는 마크다운 6개였습니다. 여기서는 형식이 제각각인 문서 39개(md · docx · xlsx · PDF · 스캔 PDF)를 읽어 벡터 DB와 지식 그래프에 넣고, 검색 방법을 같은 질문으로 견준 뒤, 그 결과를 MCP 서버로 비서에게 돌려줍니다.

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

모델은 로컬에서 돌립니다: KANANA 1.5 8B Instruct(Q8_0, Ollama)와 임베딩 모델 bge-m3. 실습 PC는 RTX 5060 Ti 16GB입니다.

## 글과 코드

| 글 | 내용 | 코드 | 실습 스크립트 |
|---|---|---|---|
| 5(1) | 프로젝트 소개: 문서가 저장소와 그래프로 들어가는 길 | 전체 | `steps/p5_etl.py` |
| 5(2) | 문서를 읽는다는 것: 형식 판단, PDF의 쪽과 표, OCR, 메타데이터 | `etl/extract.py` `etl/ocr.py` `etl/clean.py` `etl/metadata.py` | `steps/p5_ocr.py` |
| 5(3) | 청킹과 검색: 조각 나누기 3가지, pgvector와 Qdrant, 키워드·의미·하이브리드, 리랭킹 | `etl/chunk.py` `etl/embed.py` `rag/` | `steps/p5_search.py` |
| 5(4) | 온톨로지와 지식 그래프: DB가 지키는 규칙, 규칙 추출과 모델 추출 | `kg/` `etl/kg_extract.py` `etl/llm_extract.py` `etl/resolve.py` | `steps/p5_graph.py` |
| 5(5) | 데이터를 운영하기: 증분 적재, 근거 따라가기, 품질 검사, 비서에 붙이기 | `etl/pipeline.py` `etl/dq.py` `chat_ui/mcp_servers/docs/` | `steps/p5_ops.py` `steps/p5_scenarios.py` |

- **사내 문서** (`corpus/`): AI로 만든 가상 회사 "놀러가자"의 문서 39개. 4편 그룹웨어의 사람·일정·결재와 사건이 맞물립니다. 비슷한 장애, 옛 판과 새 판, 쪽을 넘는 표, 스캔본을 일부러 섞었습니다. [corpus/README.md](corpus/README.md)
- **정답** : 문서 대장(`corpus/manifest.yaml`), 골든 질문 49개(`rag/golden.yaml`), 정답 그래프(`kg/gold.yaml`). ETL·검색·그래프를 이 정답과 비교해 숫자로 봅니다.
- **지식 그래프**는 그래프 DB를 새로 띄우지 않고 PostgreSQL 표로 만들었습니다. 온톨로지(`kg/ontology.yaml`, 클래스 29개·관계 32개)를 표와 트리거로 지키고 재귀 CTE로 묻습니다.
- **비서 연결**: 사내 문서 MCP 서버가 붙으면 비서는 옛 문서 검색 대신 `search_docs` · `read_doc` · `doc_graph`를 씁니다. 답에 적힌 근거 번호가 실제 도구 결과에 있었는지는 코드가 확인합니다.

## 빠른 시작 (Windows, PowerShell)

필요한 것: Python 3.12, Node 22, Docker, Ollama, (모델용) 16GB GPU, OCR 엔진(Tesseract 또는 PaddleOCR). 자세한 것은 [docs/setup.md](docs/setup.md).

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
cd web; npm install; npm run build; cd ..
copy .env.example .env            # GROUPWARE_MCP_KEY 채우기 (NOTION_TOKEN은 선택)

docker compose -f infra/docker-compose.yml up -d          # PostgreSQL(pgvector) · Qdrant · Adminer
.\.venv\Scripts\python.exe -m infra.groupware.seed        # 그룹웨어 샘플 데이터
ollama create kanana-1.5-8b-q8 -f serving\Modelfile.q8    # GGUF 만드는 법: docs/serving.md
```

문서를 적재합니다. 스크립트가 빠진 패키지 설치, Qdrant 기동, bge-m3 내려받기까지 챙깁니다.

```powershell
$env:PYTHONIOENCODING="utf-8"
.\.venv\Scripts\python.exe steps\p5_etl.py              # 처음부터 적재 + 그래프·검색 평가
.\.venv\Scripts\python.exe steps\p5_etl.py --no-reset   # 증분: 바뀐 파일만 다시 읽는다
```

서버 네 개를 각각 띄우고 http://127.0.0.1:8100 을 엽니다. 오른쪽 위에서 사용자를 고르고(로그인 대신), 오른쪽 비서 패널에 "요청 로그는 며칠 동안 보관해? 근거 규정도 알려 줘"처럼 묻습니다.

```powershell
.\.venv\Scripts\python.exe -m uvicorn infra.groupware.app:app --port 8100
.\.venv\Scripts\python.exe -m uvicorn chat_ui.server:app --port 8200
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.groupware     # :8301
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.docs          # :8302 사내 문서
```

글마다의 실습은 [docs/testing.md](docs/testing.md#5편)에 있습니다.

```powershell
.\.venv\Scripts\python.exe steps\p5_ocr.py              # OCR 엔진 비교
.\.venv\Scripts\python.exe steps\p5_search.py --llm     # 청킹 × 검색 비교, 리랭킹·쿼리 재작성
.\.venv\Scripts\python.exe steps\p5_graph.py            # 규칙 그래프 + KANANA 추출
.\.venv\Scripts\python.exe steps\p5_ops.py              # 문서를 고치고 지웠을 때
.\.venv\Scripts\python.exe steps\p5_scenarios.py --all  # 비서에게 묻기
```

결과는 `blog/logs/`에 남습니다(이 폴더는 저장소에 올리지 않습니다).

테스트는 GPU 없이 가짜 모델·가짜 임베더로 돕니다(PostgreSQL은 떠 있어야 합니다).

```powershell
.\.venv\Scripts\python.exe -m pytest
```

5편 OCR 테스트는 Tesseract + 한국어 데이터가 있을 때만 돕니다. [docs/testing.md](docs/testing.md)

## 이 PC에서 낸 숫자 (2026-12-14, RTX 5060 Ti · bge-m3 · Tesseract)

문서 39개 → 조각 313개(제목 기준 122 · 고정 길이 57 · 의미 기준 134). 처음 적재 약 3분, 다시 적재 3초(39개 모두 "변경 없음"). 정답 그래프와 비교해 정밀도 0.98 · 재현율 0.95(규칙 추출만). 골든 질문 recall@5는 고정 길이 조각 + 하이브리드 검색이 0.915로 가장 높았습니다. 규칙은 이 문서 39개를 보며 다듬은 것이라, 숫자는 "이 문서들에 대해서는"입니다.

## 4편에서 이어받은 것

그룹웨어(메일·일정·결재)와 업무 비서 서버, Tool Calling 층, MCP 호스트와 그룹웨어 MCP 서버, Skill, 단계 계획은 4편 코드 그대로입니다. 비서 패널 ⚙의 "장별 상태"에서 4편의 장별 구성(1·2·3·5장)과 5편 구성을 바꿔 볼 수 있습니다. 4편 설명은 [example 2](https://github.com/funpinbo/local-agent_example2)와 아래 문서에 있습니다.

## 문서

| | |
|---|---|
| [구조](docs/architecture.md) | 서비스, 포트, 통신 경로, 폴더 |
| [설치와 실행](docs/setup.md) | 5편 준비(OCR·Qdrant·bge-m3), 환경 변수, 문제 해결 |
| [문서 ETL](docs/etl.md) | 형식별 추출, OCR, 청킹, 증분 적재, 품질 검사, 검색 평가, MSDF DAG |
| [온톨로지와 지식 그래프](docs/ontology.md) | 클래스·관계·제약, DB 트리거, 재귀 CTE 질의, OWL·SHACL |
| [MCP](docs/mcp.md) | 호스트와 servers.yaml, 그룹웨어 MCP 서버, 사내 문서 MCP 서버 |
| [업무 비서 서버](docs/assistant.md) | API, SSE, 장별 상태, 근거 번호 확인 |
| [데이터베이스](docs/database.md) | 스키마(groupware · agent · docs · kg · etl), 계정, 조회 예 |
| [테스트와 실습 스크립트](docs/testing.md) | pytest, 글마다의 실습 |
| [사내 문서](corpus/README.md) | 문서 39개의 구성과 일부러 넣은 함정 |
| [모델 서빙](docs/serving.md) · [그룹웨어](docs/groupware.md) · [Tool Calling 층](docs/tool-calling.md) · [Skills](docs/skills.md) · [3편 실습 코드](docs/part3.md) | 4편까지의 문서 |

## 참고

- 샘플 데이터(가상 회사 "놀러가자"의 메일·일정·결재, 사내 문서)는 모두 AI로 만든 가상 데이터입니다.
- 인증은 실습용으로 단순화했습니다(그룹웨어는 `X-User` 헤더, 그룹웨어 MCP는 서비스 키 + 요청 `_meta`의 사용자, 사내 문서 MCP는 사용자를 가리지 않습니다). DB 비밀번호도 로컬 실습용입니다. 포트는 127.0.0.1에만 묶여 있습니다. 외부에 열지 마세요.
- 이전 편 예시 코드: [example 1](https://github.com/funpinbo/local-agent_example1)(3편) · [example 2](https://github.com/funpinbo/local-agent_example2)(4편)
- 데이터 엔진 MSDF: https://github.com/funpinbo/MSDF
- 블로그: https://blog.jimmy-home.com
