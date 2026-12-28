# 테스트와 실습 스크립트

## pytest

```powershell
.\.venv\Scripts\python.exe -m pytest
```

GPU·Ollama 없이 가짜 모델로 돈다. **PostgreSQL은 떠 있어야 한다** — 테스트마다 임시 스키마(`gw_test_…`, `agent_test_…`)를 만들고 끝나면 지운다.

| 파일 | 확인 내용 |
|---|---|
| `test_groupware.py` | 그룹웨어 API (기간 필터, 결재 차례, 첨부 권한, 변경 이벤트) |
| `test_chat_ui.py` | 비서 서버 API, SSE(이어 받기 포함), CORS, 3편 실습 실행 |
| `test_toolcall.py` | 템플릿 렌더링, 결과가 붙는 모양, 틀린 호출 돌려주기, 멈춤 조건, 실행 기록 |
| `test_mcp_host.py` | 테스트용 stdio 서버(`mcp_fake_server.py`)에 실제로 붙기, JSON-RPC 엿보기, 도구 고르기 |
| `test_groupware_mcp.py` | 그룹웨어 MCP 서버(같은 프로세스/HTTP), 서비스 키, 쓰기 승인·거절·인자 수정, 장별 상태 |
| `test_skills.py` | Skill 파일, 불러오면 도구가 줄고 프롬프트가 바뀌는지 |
| `test_s1_single.py` … `test_s4_graph.py`, `test_backend.py` | 3편 실습 |
| `test_p5_kg.py` | 5편 온톨로지, 정답 그래프, 트리거(도메인·레인지·함수성·순환), 재귀 질의, 그래프 질문, SHACL |
| `test_p5_etl.py` | 5편 형식별 추출, OCR(Tesseract가 있을 때), 메타데이터, 청킹, 전체 적재, 멱등·증분, 검색, LLM 추출 방어, MSDF DAG |
| `test_p5_docs_mcp.py` | 5편 사내 문서 MCP 서버(검색·읽기·그래프, 같은 프로세스/HTTP), 비서가 옛 문서 검색을 바꿔 끼우는지, 근거 번호 확인, 장별 상태 |
| `test_p5_memory.py` | 5편 대화·기억 저장(사용자 구분, 바뀐 기억, 기한, 지우기), 모델이 고른 것 확인, 토큰 한도, 대화 요약, 새 대화에서 기억 쓰기 |
| `test_p5_steps.py` | 5편 리랭킹·쿼리 재작성(가짜 모델), 안 바뀐 문서에 모델 추출 얹기, 실습 스크립트의 계산(칸 정확도, 증분 비교) |

기성 MCP 서버(npx)는 테스트에서 띄우지 않는다(`conftest.py`가 끈다). 5편 테스트는 가짜 임베더와 qdrant-client 로컬 모드를 쓴다.

5편 OCR은 테스트에서 **Tesseract만** 쓴다(PaddleOCR은 무겁고 GPU를 탄다).
- Tesseract + 한국어 데이터가 있으면 스캔본 3개를 실제로 읽고, 글자 오류율 0.3 미만·신뢰도 75 초과를 확인한다. 기본 한국어 모델(`tessdata`)은 장비 반출 신청서에서 0.33이 나와 실패한다. 정확도 우선 모델(`tessdata_best`)을 쓴다([설치](setup.md#5편-준비-문서-etl)).
- 없으면 OCR 테스트는 건너뛰고, 스캔본은 글 없이 적재된다. 이때는 스캔본에만 있는 관계(판교 출장에 가져간 장비 등)를 못 찾아 그래프 질문 테스트가 실패할 수 있다.

## 실습 스크립트 (실제 모델)

```powershell
$env:PYTHONIOENCODING="utf-8"
.\.venv\Scripts\python.exe steps\p1_tool_calling\01_prompt_anatomy.py
.\.venv\Scripts\python.exe steps\p1_tool_calling\02_first_token.py
.\.venv\Scripts\python.exe steps\p4_scenarios.py --list
.\.venv\Scripts\python.exe steps\p4_scenarios.py --chapter 3
```

`steps/p4_scenarios.yaml`에 장별 질문(장별 상태, 사용자, 쓰기 도구를 승인할지 거절할지)을 적어 두었다. 스크립트는 비서 서버(8200)를 불러 실행하고, 결과를 `blog/logs/p4_<id>_<시각>.json`에 남긴다. 쓰기 시나리오 뒤에는 샘플 데이터를 다시 넣는다(`--keep-data`로 끈다). 같은 질문도 실행마다 결과가 달라질 수 있다.

### 5편

모두 실제 모델(bge-m3, KANANA)과 이 PC의 PostgreSQL·Qdrant로 돌고, 결과를 `blog/logs/p5_<이름>_<시각>.json/.md`에 남긴다. 먼저 `p5_etl.py`로 적재해 둔다.

```powershell
.\.venv\Scripts\python.exe steps\p5_etl.py             # 적재 + 그래프·검색 평가 (--no-reset: 증분, --llm: 모델 추출까지)
.\.venv\Scripts\python.exe steps\p5_ocr.py             # 5(2) OCR 엔진 비교: 글자 오류율, 칸 정확도, 그래프에 미친 차이
.\.venv\Scripts\python.exe steps\p5_search.py --llm    # 5(3) 청킹 3 × 검색 6, 종류별, pgvector·Qdrant 속도, 리랭킹·쿼리 재작성
.\.venv\Scripts\python.exe steps\p5_graph.py           # 5(4) 규칙 그래프에 KANANA 추출을 얹어 정답과 비교, 걸러진 이유
.\.venv\Scripts\python.exe steps\p5_ops.py             # 추가: 문서 하나를 고치고 하나를 지웠을 때 따라 바뀌는 것 (끝나면 되돌린다)
.\.venv\Scripts\python.exe steps\p5_scenarios.py --all # 추가: 문서 서버를 붙인 비서에게 묻기 (서버 네 개가 떠 있어야 한다)
.\.venv\Scripts\python.exe steps\p5_memory.py          # 5(5) 기억 고르기·찾기·쓰기
.\.venv\Scripts\python.exe steps\p5_context.py         # 5(6) 토큰 수, 한도 초과, 답이 든 조각의 자리, 대화 요약
```

| 스크립트 | 준비물 | 결과 |
|---|---|---|
| `p5_etl.py` | Docker(PostgreSQL·Qdrant), Ollama(bge-m3), OCR 엔진 | 문서·조각·임베딩·그래프 (기존 5편 데이터를 지우고 다시) |
| `p5_ocr.py` | 위 + 비교할 OCR 엔진들 (`--vlm 모델`이면 Ollama 비전 모델) | 없음 (임시 스키마에 적재하고 지운다) |
| `p5_search.py` | 적재된 DB, `--llm`이면 KANANA | 없음 (읽기만) |
| `p5_graph.py` | 적재된 DB, KANANA | 모델이 이은 관계가 그래프에 들어간다 (`extractor = llm:kanana`, 신뢰도 0.6). 다시 돌리면 걷어 내고 새로 넣는다 |
| `p5_ops.py` | 적재된 DB | 없음 (임시 폴더의 사본으로 하고 원래대로 되돌린다) |
| `p5_memory.py` | PostgreSQL, Ollama(KANANA, bge-m3) | 없음 (임시 스키마에서 하고 지운다) |
| `p5_context.py` | Ollama(KANANA) | 없음 |
| `p5_scenarios.py` | 그룹웨어 8100, 비서 8200, 그룹웨어 MCP 8301, 사내 문서 MCP 8302 | 비서 실행 기록 (`agent` 스키마) |

자세한 것은 [문서 ETL](etl.md), [온톨로지와 지식 그래프](ontology.md), [MCP](mcp.md#사내-문서-mcp-서버-chat_uimcp_serversdocs).
