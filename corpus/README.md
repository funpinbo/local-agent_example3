# 5편 사내 문서 (가상 회사 "놀러가자")

AI로 만든 가상 문서 39개다. 그룹웨어 샘플 데이터(`infra/groupware/seed.py`)의 사람·날짜·사건과 맞물리게 썼다. 모든 이름·숫자는 지어낸 것이다.

| 폴더 | 형식 | 개수 | 내용 |
| --- | --- | --- | --- |
| `llm_server/` | md | 7 | 4편까지 쓰던 운영 문서 6개 + OOM 대응 2판 (1판은 `폐지`) |
| `policy/` | PDF (텍스트층 있음, 머리글·쪽 번호) | 6 | 정보보안 규정(제1~25조·개정 이력·별표, 5쪽)·개인정보·구매·출장·문서 보존 규정, LLM 이용 지침 |
| `incidents/` | docx | 6 | 장애 보고서. 2호기 OOM·2호기 기동 실패·1호기 드라이버처럼 비슷한 사건을 섞음 |
| `meetings/` | docx | 9 | 회의록 (킥오프, 주간 회의, 회고, 로그 보관 협의, 본부 회의, 견적 검토) |
| `purchase/` | xlsx·docx | 4 | GPU 서버 견적·품의, 모니터링 라이선스 품의, 노트북 견적(헷갈리게 하는 문서) |
| `scans/` | PDF (이미지뿐, 텍스트층 없음) | 3 | 보안 예외 신청서, 장비 반출 신청서, 정보보호 서약서 |
| `guides/`, `reports/` | docx | 4 | 신규 입사자 안내, 10월 운영 보고, 세미나·판교 출장 보고 |

- 원본: `corpus_src/**.md` (맨 앞 frontmatter에 id·종류·팀·작성자·날짜·판·형식)
- 정답 메타데이터: `corpus/manifest.yaml` — 만든 파일에는 넣지 않았다. 5(2)에서 파일만 보고 메타데이터를 뽑아 이것과 비교한다.
- 골든 질문: `rag/golden.yaml` (49문항), 검증: `python -m rag.golden_check [--built]`

## 다시 만들기

```powershell
.\.venv\Scripts\python.exe -m pip install python-docx openpyxl markdown pillow playwright pyyaml
$env:CORPUS_CHROME="C:\Program Files\Google\Chrome\Application\chrome.exe"   # 또는 playwright install chromium
.\.venv\Scripts\python.exe corpus\build.py
```

스캔본은 같은 시드로 기울기·노이즈를 넣으므로 다시 만들어도 같은 모양이 나온다. 글꼴은 맑은 고딕(없으면 Noto Sans CJK)이다.

## 일부러 넣은 어려움

| 어려움 | 문서 | 5편에서 |
| --- | --- | --- |
| 텍스트층 없는 스캔 | `scans/*` | 5(2) OCR·비전 모델 |
| 표 안의 정답 (보관 기간, 결재선, 견적) | 규정 PDF, 견적 xlsx | 5(2) 파싱, 5(3) 청킹 |
| 페이지 머리글·쪽 번호가 본문에 섞임, 조 제목이 쪽 끝에 걸림, 쪽을 넘는 표 | 규정 PDF | 5(2) 파싱 |
| 병합 셀, 숫자 서식 | 견적 xlsx | 5(2) 파싱 |
| 같은 주제의 옛 판과 새 판 | `llm_server/03_oom*.md` | 5(2) 메타데이터, 5(3) 최신판 고르기 |
| 비슷한 사건이 여러 개 | 2호기 OOM / 2호기 기동 실패 / 1호기 드라이버 | 5(3) 의미 검색의 실패, 리랭킹 |
| 질문과 문서의 단어가 다름 | "그만둔 사람" ↔ "퇴사자" | 5(3) 키워드 vs 의미 검색 |
| 여러 문서를 이어야 답이 됨 | 품의서 + 구매 규정, OOM 회고 + 알림 누락 | 5(4) 관계·그래프 |
| 문서에 답이 없음 | 전기 요금, 영업 담당자 연락처 | 5(3)·5(5) 근거 없으면 "없다"고 답하기 |
