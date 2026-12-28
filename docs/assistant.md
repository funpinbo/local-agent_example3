# 업무 비서 서버

`chat_ui/server.py` (FastAPI, 8200). 그룹웨어 화면의 비서 패널이 부르는 서버이고, 3편 챗봇 화면(`/chat`)도 여기에 있다.
그룹웨어와 출처(포트)가 달라 CORS로 `127.0.0.1`·`localhost`의 모든 포트를 허용한다.

## API

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/chat/api/catalog` | 실행할 수 있는 것 목록(업무 비서 + 3편 실습 23개)과 선택지 |
| POST | `/chat/api/run` | 실행 시작. `{key, text, user, stage, skills, …}` → 작업 |
| GET | `/chat/api/run/{id}?since=n` | 폴링: n번째 이후 이벤트와 상태 |
| GET | `/chat/api/run/{id}/events` | **SSE**: 이벤트마다 `event: step`(id = 순번), 상태가 바뀌면 `event: status`. done/error에서 닫는다. 결정 대기 중에도 열려 있다. `Last-Event-ID`로 이어 받기, 15초마다 keep-alive |
| POST | `/chat/api/run/{id}/resume` | 사람의 결정 `{action: approve\|reject\|edit, args?, comment?, title?}` |
| GET | `/chat/api/mcp` | MCP 서버 상태, 연결할 때 오간 메시지 |
| POST | `/chat/api/mcp/connect` | MCP 서버에 지금 붙기 |
| GET | `/chat/api/memories` | 지금 사용자(`X-User`)의 기억. `?old=true`면 바뀌기 전 내용까지 |
| DELETE | `/chat/api/memories/{id}` | 기억 지우기 (바뀌기 전 내용 포함) |
| DELETE | `/chat/api/conversations/{id}` | 대화 원문과 요약 지우기 |
| GET/POST/DELETE | `/chat/api/uploads` | 문서 질문용 문서 올리기(MSDF 색인) |
| GET | `/chat/files/{name}` | 비서가 만든 docx 내려받기 |

## 업무 비서 (`key: "assistant"`)

| 입력 | 설명 |
|---|---|
| `text` | 질문 |
| `user` | 그룹웨어 사용자. 그룹웨어 MCP 호출에 "누구 대신"으로 실리고 시스템 프롬프트 이름이 된다 |
| `stage` | 장별 도구 구성. `1` 비서 코드 안의 도구만(3편 그룹웨어 읽기 10 + 문서 검색) / `2` + 기성 MCP(time·filesystem·notion) / `3` + 그룹웨어 MCP(비서 코드의 그룹웨어 도구는 빠진다) / `5` 3 + Skill + 단계 계획(4편의 서비스 기본) / `p5` 5 + 사내 문서 MCP 서버 (5편, 값을 주지 않았을 때) / `p5m` p5 + 기억 + 컨텍스트 관리 (5편, 화면의 기본값). 1~5는 4편 재현용이라 문서 서버를 붙이지 않는다 |
| `skills` | `on`/`off`. 주면 `stage`보다 우선 |
| `memory` | `on`/`off`. 긴 기억 찾기·저장. 주면 `stage`보다 우선 |
| `context` | `on`/`off`. 토큰 한도에 맞춰 고르기, 대화 요약, 도구 결과 줄이기. 주면 `stage`보다 우선 |
| `conversation` | 대화 id. 같은 id면 앞 턴을 이어서 본다 |

쓰기 도구(그룹웨어 MCP의 메일·일정·결재)가 호출되면 실행이 `waiting`이 되고 `interrupt`에 `{kind: "tool", tool, server, args, description}`이 실린다. `resume`으로 승인·거절·인자 수정.

## 이벤트 종류 (타임라인)

| 종류 | 내용 |
|---|---|
| `state` | 설정·상태 (장별 상태 등) |
| `mcp_status` | MCP 서버 상태 |
| `skills` / `skill` | Skill 목록 / Skill을 불러옴(도구 수 변화) |
| `tools` | 이번에 붙인 도구와 출처(`local`, `mcp:<서버>`, `skill`), JSON Schema |
| `llm_raw` | 모델 호출 한 번: 프롬프트 전체, 이번에 붙은 글자, 모델이 쓴 글자, 토큰 수, 첫 토큰 후보, HTTP 요청 |
| `parsed` | 파서 판정과 호출 JSON |
| `mcp` | MCP JSON-RPC 메시지(보냄/받음) 원문 |
| `approval` | 사람의 결정(승인/거절, 고친 인자) |
| `tool` | 도구 실행 결과 |
| `interrupt` / `human` / `error` | 결정 대기 / 사람 입력 / 오류 |

3편 실습(`s1_01` … `s4_05`, `chat_qa`)은 `ai`, `tool`, `state`, `msdf` 이벤트를 낸다.

## 비서 패널 (`web/src/assistant/`)

채팅, 과정 타임라인(위 이벤트를 펼쳐 보기), 답과 근거 표시, docx 내려받기, 승인 카드(쓰기 도구: 인자 JSON을 고쳐 실행 / 의견과 함께 거절, 3편 Human-in-the-loop: 상신 승인), ⚙ 설정(실행할 설계, 장별 상태, SSE/폴링, MCP 서버 목록과 연결, 문서 올리기), 패널 넓게.

## 근거 번호 확인 (5편)

답이 끝나면 코드가 답에 적힌 근거 번호(`[mail:12]`, `[POL-SEC#f12]`처럼 대괄호 안에 `:`나 `#`가 있는 것)를 모아, 이번 실행과 같은 대화의 앞 턴에서 도구가 돌려준 결과에 그 번호가 있었는지 본다(`assistant.check_citations`). 결과에 없는 번호가 있으면 답 끝에 "⚠ 확인: …은(는) 이번에 도구가 돌려준 결과에 없는 번호입니다"를 덧붙이고, 타임라인에 `state`(node `citations`) 이벤트로 남긴다. 근거를 달라고 모델에게 시키는 것과, 단 근거가 진짜인지 확인하는 것을 나눈 것이다. 번호가 진짜인지만 보고, 그 조각이 답의 내용을 실제로 뒷받침하는지는 보지 않는다.
