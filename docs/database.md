# 데이터베이스

PostgreSQL 18 + pgvector 0.8.7 (`pgvector/pgvector:0.8.7-pg18`), Docker. DB `office`, 포트 15432.

```powershell
docker compose -f infra/docker-compose.yml up -d
```

## 계정과 스키마 (`infra/db/init/00_roles.sql`, 컨테이너를 처음 만들 때 한 번)

| 계정 | 스키마 | 사용처 |
|---|---|---|
| `groupware` | `groupware` | 그룹웨어 서버만 |
| `assistant` | `agent`, `docs`, `kg`, `etl` | 업무 비서 (그룹웨어 스키마 권한 없음) |
| `postgres` | 전체 | 관리 |

비서가 그룹웨어 데이터를 보려면 반드시 그룹웨어 API(→ MCP 서버)를 거친다. 이 경계를 코드가 아니라 DB 권한으로 지킨다. 두 계정 모두 데이터베이스에 스키마를 만들 수 있다(테스트는 임시 스키마를 만들고 지운다).

## 마이그레이션

`infra/db/migrations/<스키마>/NNN_*.sql`을 순서대로 적용하고 `schema_migrations`에 기록한다(`infra/groupware/db.py`의 `migrate`). 그룹웨어는 `seed`가, 비서 기록은 첫 실행 때 적용한다.

### `groupware`

`users`, `mails` + `mail_recipients`(받는 사람·참조·읽음), `events` + `event_attendees`, `approvals` + `approval_lines`(결재선 한 칸 = 한 행, 결정이 채워진 행이 곧 이력) + `approval_attachments`, `webhooks`, `outbox_events`(변경 이벤트).

### `agent` — 비서 실행 기록

| 테이블 | 내용 |
|---|---|
| `runs` | 실행 하나 (질문, 사용자, 모델, 멈춘 이유, 답) |
| `llm_calls` | 모델 호출 한 번: **모델이 본 프롬프트 원문, 쓴 글자 원문**, 토큰 수, 시간, 첫 토큰 후보, HTTP 요청 |
| `tool_calls` | 도구 호출: 이름, 인자, 결과, 성공 여부, 시간 |
| `mcp_messages` | MCP JSON-RPC 메시지 원문 (보냄/받음) |
| `conversations` | 대화 하나: 요약, 어느 턴까지 요약했는지 (5편) |
| `turns` | 질문과 답 하나, 실행한 도구 (5편) |
| `memories` | 기억 하나: 종류, 내용, 상태, 나온 턴, 기한, `vector(1024)` (5편, [기억과 컨텍스트](memory.md)) |

### `docs` — 사내 문서 (5편)

| 테이블 | 내용 |
|---|---|
| `documents` | 문서 하나 (대장 번호, 경로, 제목·종류·팀·작성자·날짜·판·상태, sha256, 칸별 출처, 파서 결과) |
| `chunks` | 조각 하나 (방식 fixed·structure·semantic, 제목 경로, 쪽, 전문 검색용 `tsv`) |
| `embeddings` | (글 sha256, 모델) → `vector(1024)`, HNSW 색인 |

### `kg` — 지식 그래프 (5편)

`class`·`property`(온톨로지), `entity`·`edge`(그래프), `alias`(이름 → id), `evidence`(근거: 원천·조각·구절·추출기). 규칙은 [온톨로지 문서](ontology.md).

### `etl` — 적재 기록 (5편)

`runs`(실행 하나: 설정·통계·품질 검사), `file_state`(파일마다 마지막 sha256), `events`(단계별 기록), `source_snapshot`(그룹웨어 마지막 응답).

세 스키마 모두 `assistant` 계정이 만든다(첫 적재 때 마이그레이션). Qdrant는 docker compose의 `qdrant` 서비스(127.0.0.1:6333).

## 조회 예

```powershell
docker exec -it local-agent-postgres-1 psql -U assistant -d office
```

```sql
SET search_path TO agent;
SELECT id, left(input, 40), stop_reason, started_at FROM runs ORDER BY started_at DESC LIMIT 20;
SELECT seq, prompt_tokens, output_tokens, ms, first_token->0->>'token', left(output, 80)
  FROM llm_calls WHERE run_id = '<id>' ORDER BY seq;
SELECT seq, name, args, ok, left(result, 100) FROM tool_calls WHERE run_id = '<id>' ORDER BY seq;
SELECT server, direction, method, rpc_id, bytes FROM mcp_messages WHERE run_id = '<id>' ORDER BY id;
```

관리 화면: Adminer http://127.0.0.1:8081 (서버 `postgres`).
