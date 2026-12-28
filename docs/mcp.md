# MCP

## MCP 호스트 (`chat_ui/agent/mcp_host.py`)

비서가 여러 MCP 서버에 붙어 도구를 받아 오고 부른다. `mcp` Python SDK 2.x, 스펙 2026-07-28(옛 서버는 SDK가 `initialize` 핸드셰이크로 되돌아가 붙는다).

- 서버마다 연결을 하나씩 길게 열어 둔다(stdio면 자식 프로세스가 계속 떠 있다). MCP 세션은 연 작업에서 닫아야 해서 서버마다 asyncio 작업 하나 + 요청 큐를 두고, 동기 코드(비서 루프)는 큐로 요청한다.
- 전송을 한 겹 감싸(Tap) 보내고 받은 JSON-RPC 메시지를 그대로 이벤트로 낸다 → 패널 타임라인, `agent.mcp_messages`.
- 서버 도구는 `Tool(source="mcp:<서버>")`로 바뀌어 비서 코드의 도구와 같은 프롬프트에 들어간다.
- Windows에서 `npx`는 셸 스크립트라 그대로 실행이 안 된다(WinError 193) → `npx.cmd`를 찾아 쓴다.

### `chat_ui/agent/servers.yaml`

```yaml
servers:
  groupware:
    transport: http
    url: http://127.0.0.1:8301/mcp
    headers:
      Authorization: "Bearer ${GROUPWARE_MCP_KEY}"   # .env
    pass_user: true            # 요청마다 _meta["local.office/user"] = 지금 사용자
  time:
    transport: stdio
    command: ${PYTHON}
    args: ["-m", "mcp_server_time", "--local-timezone", "Asia/Seoul"]
    read_only: true
  filesystem:
    transport: stdio
    command: npx
    args: ["-y", "@modelcontextprotocol/server-filesystem@2.3.0", "${ROOT}/output"]
    read_only: true
    tools: [list_directory, read_text_file, search_files, get_file_info]
  notion:
    transport: stdio
    command: npx
    args: ["-y", "@notionhq/notion-mcp-server@2.6.1"]
    env: {NOTION_TOKEN: ${NOTION_TOKEN}}
    read_only: true
    verified_read: [API-post-search, API-query-data-source]
    tools: [API-post-search, API-query-data-source, API-retrieve-page-markdown]
```

| 설정 | 설명 |
|---|---|
| `${이름}` | 환경 변수 또는 `.env`. `${PYTHON}` = 지금 파이썬, `${ROOT}` = 프로젝트 폴더. 값이 없으면 그 서버는 `needs_env`로 건너뛴다 |
| `read_only` | 서버가 `readOnlyHint`를 단 도구만 붙인다 |
| `verified_read` | 서버 표시와 달리 우리가 읽기라고 확인한 도구 (Notion 서버는 HTTP POST면 모두 "쓰기"로 표시한다) |
| `tools` | 그중 이것만 붙인다 (도구가 늘면 프롬프트가 커지고 8B가 고르기 어려워진다) |
| `pass_user` | 요청 `_meta`에 지금 사용자를 싣는다 |

annotation은 스펙상 "힌트"이고 믿을 수 없는 서버의 것은 판단에 쓰지 말라고 되어 있다. 그래서 허용 목록을 같이 둔다.

## 그룹웨어 MCP 서버 (`chat_ui/mcp_servers/groupware/`)

```powershell
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.groupware        # http://127.0.0.1:8301/mcp
```

`MCPServer`, Streamable HTTP(stateless). 안에서 그룹웨어 REST를 부른다.

| 도구 | 종류 | 설명 |
|---|---|---|
| `find_mails(query, since, until, box, limit)` | 읽기 | 기간은 날짜 범위(until 포함), 결과에 ref·이름(팀)·앞부분 |
| `read_mail(mail_id)` | 읽기 | |
| `find_events(since, until, query)` | 읽기 | |
| `find_approvals(query, status, since, until, role)` | 읽기 | query는 제목·본문·종류·사람 이름·팀·결재 의견. 마지막 결재 의견(반려 사유)까지 |
| `read_approval(approval_id)` | 읽기 | 이력 전체 |
| `people(query)` | 읽기 | |
| `send_mail(to, subject, body, cc)` | 쓰기 | 이름이나 아이디 |
| `create_event(title, start, end, attendees, location, memo)` | 쓰기 | |
| `submit_approval(kind, title, body, line)` | 쓰기 | |
| `decide_approval(approval_id, decision, comment)` | 쓰기 | `destructiveHint` |

리소스 `gw://people`, 프롬프트 `monthly_report(month)`.

**인증(실습용 단순화)**
- 서비스 키: `Authorization: Bearer $GROUPWARE_MCP_KEY` — 없거나 틀리면 401. 누가 이 서버를 부를 수 있나.
- 사용자: 요청 `_meta["local.office/user"]` — 누구 대신 부르나. 서버가 그룹웨어 `X-User`로 바꿔 부른다. 실제 서비스라면 사용자별 OAuth 위임 토큰이 들어갈 자리다.

**오류**: 일반 예외는 SDK가 "Error executing tool …"으로 가린다. 모델이 읽고 고칠 수 있게 `ToolError`로 글을 넘긴다.

**쓰기 승인은 서버가 아니라 비서(클라이언트)가 한다** — 서버는 `readOnlyHint=false`만 단다.

SDK 메모: Python SDK 2.x의 `streamable_http_client`에는 `headers` 인자가 없다. `create_mcp_http_client(headers=…)`로 만든 HTTP 클라이언트를 넘긴다.

## 사내 문서 MCP 서버 (`chat_ui/mcp_servers/docs/`)

5편에서 만든 서버. ETL이 적재한 문서 조각(`docs` 스키마)과 지식 그래프(`kg` 스키마)를 도구 세 개로 내준다. 모두 읽기 전용이다.

```powershell
.\.venv\Scripts\python.exe -m chat_ui.mcp_servers.docs        # http://127.0.0.1:8302/mcp
```

| 도구 | 설명 |
|---|---|
| `search_docs(query, k, type, team, include_obsolete)` | 질문과 가까운 조각. 기본은 고정 길이 조각 + 키워드·의미 합치기(`DOCS_STRATEGY`, `DOCS_METHOD`). 폐지된 옛 판은 기본으로 뺀다. Ollama가 꺼져 있으면 키워드 검색만 하고 그렇게 알린다 |
| `read_doc(ref)` | 문서 번호(`POL-SEC`)면 문서 정보와 목차, 조각 ref(`POL-SEC#f12`)면 그 조각의 원문과 앞뒤 조각. 새 판이 있으면 `superseded_by` |
| `doc_graph(name, relation)` | 사람·팀·문서·장애·서버 이름으로 그래프의 대상을 찾아 이어진 것들과 근거 조각. 모델이 이은 관계에는 `by: 모델 추정`이 붙는다 |

결과마다 `ref`가 붙는다: `문서번호#조각` (`f` 고정 길이, `s` 제목 기준, `m` 의미 기준). 비서는 이 ref를 답의 근거로 단다.

- `servers.yaml`의 `docs`가 붙으면 비서 코드 안의 옛 문서 검색(`doc_search`, md 6개 + BM25)은 빠진다. 4편 장별 상태(1~5장)에서는 붙이지 않는다([업무 비서 서버](assistant.md)).
- 서버는 조각 목록과 키워드 색인을 메모리에 두고, ETL이 다시 돌면(마지막 실행 번호가 바뀌면) 새로 읽는다.
- 그룹웨어 MCP와 달리 사용자를 가리지 않는다. 문서마다 볼 수 있는 사람이 다른 회사라면 `_meta`의 사용자로 조각을 걸러야 하는 자리다(이 실습에서는 하지 않았다).
