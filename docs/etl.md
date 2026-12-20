# 문서 ETL (5편)

사내 문서 39개(md·docx·xlsx·PDF·스캔 PDF)와 그룹웨어 API를 읽어 Postgres(문서·조각·pgvector), Qdrant, 지식 그래프(kg 스키마)에 넣는다.

```powershell
$env:PYTHONIOENCODING="utf-8"
.\.venv\Scripts\python.exe steps\p5_etl.py            # 준비(패키지·Qdrant·bge-m3)까지 스스로 하고 적재·평가
.\.venv\Scripts\python.exe steps\p5_etl.py --llm      # + KANANA 관계 추출
.\.venv\Scripts\python.exe steps\p5_etl.py --no-reset # 증분 (바뀐 파일만)
```

결과는 `blog/logs/p5_etl_<시각>.json`과 `.md`(글에 옮길 표)에 남는다.

## 단계

| 단계 | 파일 | 하는 일 | 일부러 넣은 어려움 |
|---|---|---|---|
| 찾기 | `etl/extract.py` `discover` | 확장자가 아니라 파일 앞부분으로 형식 판단, sha256 | 글자층 없는 PDF → `scan` |
| 읽기 | `etl/extract.py` | 형식마다 파서 → 같은 모양의 `Block`(heading·para·list·table) | PDF 머리글·바닥글, 쪽을 넘는 표, docx 병합 셀, xlsx 병합 제목·숫자 서식 |
| OCR | `etl/ocr.py` | Tesseract(전처리: 점 잡음·회색 바탕·표 테두리 제거) / PaddleOCR / 비전 모델 | 글자 오류("AI플랫폼팀" → "시플랫폼팀"), 한 글자씩 띄운 인식 |
| 정리 | `etl/clean.py` | NFC, ①②③ 항 나누기, OCR 사전 교정, 제목 경로 | |
| 메타데이터 | `etl/metadata.py` | 파일만으로 뽑기 → 문서 대장으로 빈칸 채우기, 칸별 출처 | md에는 문서 번호가 없다, docx 만든 날짜는 서식 파일 날짜 |
| 청킹 | `etl/chunk.py` | fixed · structure · semantic | 조 제목과 본문, 표 행 |
| 그래프 추출 | `etl/kg_extract.py` | 문서 종류별 규칙 + 그룹웨어 + 문서끼리 잇기 | 같은 결재가 문서와 그룹웨어에 따로 있음 |
| LLM 추출 | `etl/llm_extract.py` | 규칙이 못 잇는 관계 (ledTo·similarTo·partOf…) | 지어낸 id·관계·근거를 걸러야 한다 |
| 임베딩 | `etl/embed.py` | bge-m3 (Ollama, 1024차원), 글 sha256으로 캐시 | |
| 적재 | `etl/load_pg.py` `etl/load_qdrant.py` `kg/store.py` | 문서 단위로 지우고 다시 넣기, 근거 단위로 그래프 걷어 내기 | |
| 품질 검사 | `etl/dq.py` | 문서·조각·임베딩·Qdrant 개수, 메타데이터, OCR 신뢰도, 그래프 위반 | |

## OCR

`--ocr auto`(기본값)는 PaddleOCR → Tesseract 순으로 실제로 도는 엔진을 고른다. `--ocr tesseract | paddle | vlm | none`으로 정할 수 있다. 테스트는 Tesseract만 쓴다. 설치는 [setup.md](setup.md#5편-준비-문서-etl).

스캔본 3개의 글자 오류율(CER, 원본 md와 비교, 낮을수록 좋다):

| 스캔본 | Tesseract `tessdata` | Tesseract `tessdata_best` | PaddleOCR 3.8 (GPU) |
|---|---|---|---|
| 보안 예외 신청서 SCN-1024 | 0.293 | 0.185 | 0.060 |
| 장비 반출 신청서 SCN-1104 | 0.331 | 0.197 | 0.064 |
| 정보보호 서약서 SCN-1020 | 0.135 | 0.105 | 0.045 |

- **교정 사전**: `etl/clean.py`의 `ocr_fix`가 사전 낱말과 3글자 이상 겹치고 충분히 비슷한 토막을 사전 낱말로 바꾼다. 사전은 `etl/pipeline.py`의 `build_resolver`가 만든다(그룹웨어 사람·팀 이름 + 고정 낱말).
- **규칙이 글자 그대로 찾는 낱말은 사전에도 넣는다.** 그래프 규칙은 "자산번호 NG-EQ-0417"에서 장비를 뽑는데, Tesseract는 "차산번호"로 읽는다. 사전에 "자산번호"가 있어야 고쳐진다. 새 규칙을 쓸 때 같이 챙긴다.
- **알려진 한계**: Tesseract는 서약서 표의 `소속 | AI플랫폼팀` 줄을 `[24 | ree`로 읽는다. 사전으로도 되살릴 수 없어 김민재의 소속(`memberOf`)이 빠지고, 품질 검사에 경고(`그래프: 최소 개수(min) | warn`)가 하나 남는다. PaddleOCR에서는 생기지 않는다.

## 증분과 멱등

- `etl.file_state`에 파일마다 sha256. 다음 실행은 **새 파일·바뀐 파일만** 다시 읽는다(OCR 포함). 안 바뀐 파일은 `docs.documents.parsed`에 저장해 둔 파서 결과를 쓴다.
- 지워진 파일: 문서·조각·Qdrant 점을 지우고, 그 문서가 근거였던 그래프 사실을 걷어 낸다. 다른 문서에도 근거가 있는 사실(예: 다른 견적표에도 있는 공급사)은 남는다.
- 그룹웨어 사실과 문서끼리 잇는 사실(`rule:cross`)은 매번 다시 계산한다. 그룹웨어가 꺼져 있으면 지난번 응답(`etl.source_snapshot`)을 쓰고 경고를 남긴다.
- 같은 입력으로 두 번 돌리면 두 번째는 아무것도 바꾸지 않는다 (`tests/test_p5_etl.py::test_rerun_changes_nothing`).
- 임베딩은 `(글 sha256, 모델)`로 캐시: 청킹 방식이 달라도 같은 글이면 다시 계산하지 않는다.

## 근거 따라가기 (계보)

그래프 엣지 → `kg.evidence`(원천 문서 id, 조각 id, 근거 구절, 추출기, 실행 id) → `docs.chunks` → `docs.documents.path` → 원본 파일.

```sql
SET search_path TO kg, docs, public;
SELECT e.src, e.prop, e.dst, v.extractor, v.chunk_id, left(v.quote, 60)
  FROM edge e JOIN evidence v ON v.edge_id = e.id WHERE e.src = 'incident:INC-1008';
```

## MSDF

| DAG | 노드 | 결과 |
|---|---|---|
| `doc_etl` | `etl.scan(root, embedder, ocr)` → `etl.ingest(files)` | 실행 보고서. scan 결과가 그대로면 ingest는 캐시 |
| `doc_find` | `etl.find(q, k, method, strategy, embedder)` | 조각 목록 |
| `graph_ctx` | `etl.graph(q)` | 질문 속 이름 주변 부분 그래프 + 근거 조각 |

서비스 파일은 `infra/msdf/services/etl_service.py` (`etl.py`로 두면 `etl` 패키지를 가린다). remote 모드에서는 문서 폴더가 바뀌면 `invalidate("scan")`.

## 검색 평가

`python -m rag.evaluate --methods bm25,fts,pgvector,qdrant,hybrid,graph --qdrant http://127.0.0.1:6333`
골든 질문 49개(`rag/golden.yaml`). 근거 하나는 "그 문서의 조각 하나에 정답 구절이 모두 있음"으로 센다.

`steps/p5_search.py`가 청킹 3 × 검색 6을 한 번에 돌리고, 질문 종류별 결과, pgvector·Qdrant의 검색 시간, 폐지된 판을 거르지 않았을 때, 답 없는 질문의 점수를 같이 낸다. `--llm`을 주면 KANANA로 후보를 다시 줄 세우는 리랭킹과 질문을 다른 말로 바꿔 여러 번 찾는 쿼리 재작성(`rag/rerank.py`)도 같은 질문으로 잰다.

임베딩 호출은 연결 하나를 계속 쓴다(`etl/embed.py`). 요청마다 새로 연결하던 때는 이 PC에서 질문 하나를 임베딩하는 데 2초 넘게 걸려, 검색 평가가 청킹 방식마다 7분씩 걸렸다. 같은 질문의 벡터는 검색 방법끼리 나눠 쓴다(`rag/search.py`).

## 모델 추출만 따로

`steps/p5_graph.py`는 문서를 다시 읽지 않고(`Config.llm_all`) 문서마다 KANANA를 한 번씩 불러 규칙이 못 이은 관계를 얹는다. 통과한 관계는 `extractor = llm:kanana`, 신뢰도 0.6으로 들어가고, 다시 돌리면 그 근거만 걷어 내고 새로 넣는다. 걸러진 관계는 이유와 함께 `blog/logs/p5_graph_*.json`에 남는다.

## 알고 쓰기

- 규칙 추출기는 이 문서 39개를 보며 다듬었다. 정답 그래프와 비교한 숫자는 "이 문서들에 대해서는"이다. 새 양식의 문서가 들어오면 규칙을 늘리거나 LLM 쪽으로 넘겨야 한다.
- 작성자·관리 팀(`authoredBy`, `ownedBy`)은 대부분 문서 대장에서 온다. 파일만으로 뽑은 정확도는 보고서의 메타데이터 표에 따로 있다.
- 클라우드 작업 공간의 테스트는 PostgreSQL 16 + pgvector 0.6, 가짜 임베더로 돌았다. 이 PC는 PostgreSQL 18 + pgvector 0.8.7, bge-m3. 벡터 검색 숫자는 이 PC에서 낸 것만 글에 쓴다.
