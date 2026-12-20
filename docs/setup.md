# 설치와 실행 (Windows 11, PowerShell)

## 필요한 것

| 무엇 | 확인한 버전 | 비고 |
|---|---|---|
| Python | 3.12 | |
| Node.js | 22 | 웹 화면 빌드 |
| Docker Desktop | 28 | PostgreSQL |
| Ollama | 0.40 | 모델 서빙 |
| GPU | RTX 5060 Ti 16GB | Q8_0 + 컨텍스트 16k가 약 10GB |

테스트는 GPU·Ollama 없이 돈다(가짜 모델). PostgreSQL은 필요하다.

## 1. 설치

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m common.templates.make_templates      # 3편 docx 양식
cd web; npm install; npm run build; cd ..                          # 그룹웨어 화면
copy .env.example .env                                             # 값 채우기 (아래)
```

`.env`
- `GROUPWARE_MCP_KEY` — 비서가 그룹웨어 MCP 서버를 부를 때 쓰는 서비스 키. 아무 긴 문자열.
- `NOTION_TOKEN` — (선택) Notion MCP. 없으면 Notion 서버는 "설정 필요"로 건너뛴다.

## 2. 모델

[serving.md](serving.md) 순서대로 GGUF를 만들고 등록한다.

```powershell
ollama create kanana-1.5-8b-q8 -f serving\Modelfile.q8
```

## 3. DB와 샘플 데이터

```powershell
docker compose -f infra/docker-compose.yml up -d
.\.venv\Scripts\python.exe -m infra.groupware.seed        # groupware 스키마를 지우고 다시 만든다
```

샘플 데이터는 AI로 만든 가상 회사 "놀러가자"의 2026년 10~11월 메일·일정·결재다. 11월 결재는 3편 실습(재계획)을 위해 일부러 비워 두었다. 비서로 메일을 보내거나 결재를 올렸다면 이 명령으로 되돌린다.

## 4. 서버 띄우기 (각각 다른 창)

```powershell
.\.venv\Scripts\python.exe -m uvicorn infra.groupware.app:app --port 8100
.\.venv\Scripts\python.exe -m uvicorn chat_ui.server:app --port 8200
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.groupware
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.docs          # 5편: 사내 문서 MCP 서버 (먼저 steps\p5_etl.py로 적재)
```

http://127.0.0.1:8100 을 열면 그룹웨어 화면 오른쪽에 비서 패널이 있다. 오른쪽 위에서 사용자를 고른다(로그인 대신).
기성 MCP 서버(time, filesystem, notion)는 비서가 첫 질문 때 띄운다. filesystem·notion은 `npx`로 내려받으므로 처음 한 번은 오래 걸린다.

## 5편 준비 (문서 ETL)

`steps/p5_etl.py`는 패키지·Qdrant·bge-m3를 스스로 챙긴다. 직접 하려면:

```powershell
docker compose -f infra/docker-compose.yml up -d     # PostgreSQL + Qdrant(:6333) + Adminer(:8081)
ollama pull bge-m3                                   # 임베딩 모델 (1024차원)
```

스캔본 3개를 읽을 OCR 엔진이 하나 있어야 한다. 둘 다 없으면 스캔본은 글 없이 적재된다.

| 엔진 | 확인한 버전 | 누가 쓰나 |
|---|---|---|
| Tesseract | 5.4.0 + 한국어 `tessdata_best` | 테스트(`test_p5_etl.py`), `--ocr tesseract` |
| PaddleOCR | 3.8.0 + paddlepaddle-gpu 3.3.1 (CUDA 12.9) | `steps/p5_etl.py`의 기본값 `--ocr auto`가 먼저 고른다 |

**Tesseract.** 설치본에는 영어만 들어 있다. 한국어는 정확도 우선 모델(`tessdata_best`)을 따로 넣는다. 기본 모델(`tessdata`)은 장비 반출 신청서에서 글자 오류율이 0.33으로 테스트 기준(0.3)을 넘는다.

```powershell
winget install --id UB-Mannheim.TesseractOCR -e
# 관리자 PowerShell에서
Invoke-WebRequest https://github.com/tesseract-ocr/tessdata_best/raw/main/kor.traineddata -OutFile "C:\Program Files\Tesseract-OCR\tessdata\kor.traineddata"
& "C:\Program Files\Tesseract-OCR\tesseract.exe" --list-langs        # eng, kor, osd
```

**PaddleOCR.** 스캔본 오류율이 Tesseract의 1/3 정도로 낮지만 무겁다. RTX 50 시리즈는 CUDA 12.9 빌드가 필요하다. GPU가 없으면 `paddlepaddle`(CPU)을 넣는다(많이 느리다).

```powershell
.\.venv\Scripts\python.exe -m pip install paddlepaddle-gpu==3.3.1 -i https://www.paddlepaddle.org.cn/packages/stable/cu129/
.\.venv\Scripts\python.exe -m pip install paddleocr
```

## 환경 변수

| 이름 | 기본값 | |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434` | |
| `LLM_MODEL` | `kanana-1.5-8b-q8` | |
| `LLM_TEMPERATURE` | `0.2` | |
| `LLM_NUM_CTX` | `16384` | |
| `LLM_NUM_PREDICT` | `2048` | 출력 길이 상한 |
| `GROUPWARE_URL` | `http://127.0.0.1:8100` | 비서·MCP 서버가 부르는 그룹웨어 |
| `GROUPWARE_DSN` | `postgresql://groupware:groupware@127.0.0.1:15432/office` | |
| `GROUPWARE_SCHEMA` | `groupware` | |
| `AGENT_DSN` | `postgresql://assistant:assistant@127.0.0.1:15432/office` | 실행 기록 |
| `AGENT_SCHEMA` | `agent` | |
| `GROUPWARE_MCP_KEY` | (.env) | |
| `NOTION_TOKEN` | (.env) | |
| `MSDF_MODE` | `local` | 3편 데이터 엔진. [part3.md](part3.md) |
| `VITE_AGENT_URL` | `http://<현재 호스트>:8200` | 웹 화면 빌드 때 비서 주소 |
| `ASSISTANT_DSN` | `postgresql://assistant:assistant@127.0.0.1:15432/office` | 5편 문서·조각·실행 기록 |
| `KG_DSN` | `ASSISTANT_DSN`과 같음 | 5편 지식 그래프 |
| `QDRANT_URL` | `http://127.0.0.1:6333` | `steps/p5_etl.py`의 기본값. MSDF 서비스는 비어 있으면 Qdrant 적재를 건너뛴다 |
| `EMBED_MODEL` | `bge-m3` | Ollama 임베딩 모델 |
| `CORPUS_ROOT` | `corpus` | 적재할 문서 폴더 |
| `TESSERACT_EXE` | PATH → `C:\Program Files\Tesseract-OCR\tesseract.exe` | |
| `PADDLE_DEVICE` | GPU가 있으면 `gpu:0`, 없으면 `cpu` | |
| `VLM_MODEL` | `qwen2.5vl:7b` | `--ocr vlm`일 때 |
| `DOCS_MCP_URL` | `http://127.0.0.1:8302/mcp` | 비서가 붙는 사내 문서 MCP 서버 |
| `DOCS_STRATEGY` / `DOCS_METHOD` | `fixed` / `hybrid` | 사내 문서 MCP 서버가 찾는 조각 종류와 검색 방법 (`steps/p5_search.py` 결과를 보고 정한다) |
| `DOCS_EMBEDDER` | `ollama` | 질문 임베딩 (`fake`는 테스트용) |
| `DOCS_MCP_KEY` | (없음) | 주면 사내 문서 MCP 서버가 `Authorization: Bearer`를 확인한다 |

DB 비밀번호는 로컬 실습용이다(`infra/db/init/00_roles.sql`). 외부에 열지 않는다(compose는 127.0.0.1에만 묶는다).

> compose의 `ports`에서 `127.0.0.1:`을 지우지 않는다. `"6333:6333"`처럼 IP 없이 쓰면 Docker는 모든 네트워크(0.0.0.0)에 포트를 연다. Docker Desktop은 설치할 때 자기 백엔드를 윈도 방화벽 예외로 등록하므로 방화벽도 그대로 통과한다. 공유기 없이 공인 IP에 물린 PC라면 비밀번호 없는 Redis나 trust 인증 PostgreSQL은 몇 분 안에 인터넷 스캐너에게 털린다.

## 문제가 생기면

- **Docker가 안 뜬다** (`dockerInference … cannot be accessed`) — `%LOCALAPPDATA%\Docker\run`에 남은 소켓 파일 문제. Docker Desktop을 끄고 이 폴더 이름을 바꾼 뒤 다시 켠다.
- **5432 포트를 쓸 수 없다** — 다른 PostgreSQL이 쓰고 있다. 이 프로젝트는 15432를 쓴다.
- **`npx` 실행 오류 (WinError 193)** — 비서가 `npx.cmd`를 찾아 쓴다. Node가 PATH에 있는지 확인.
- **PaddleOCR가 CPU에서 `NotImplementedError (ConvertPirAttribute2RuntimeAttribute)`** — paddlepaddle 3.3 CPU의 oneDNN 실행기 문제. `etl/ocr.py`가 `enable_mkldnn=False`로 끈다. 직접 PaddleOCR을 부를 때도 같은 옵션을 준다.
- **5편 OCR 테스트가 오류율 0.33으로 실패** — Tesseract 기본 한국어 모델이다. `tessdata_best`의 `kor.traineddata`로 바꾼다(위 5편 준비).
- **비서 패널이 "붙지 못했습니다"** — 8200 서버가 떠 있는지, 그룹웨어 화면을 다른 호스트 이름으로 열었다면 `VITE_AGENT_URL`.
