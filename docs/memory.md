# 기억과 컨텍스트

5편에서 업무 비서에 붙인 두 가지다. `chat_ui/agent/memory.py`는 대화와 기억을 저장하고, `chat_ui/agent/context.py`는 저장한 것 중 이번 질문에 무엇을 넘길지 토큰 한도 안에서 고른다. 비서 패널 ⚙의 "장별 상태"에서 `p5m`을 고르면 둘 다 켜진다(화면의 기본값).

```mermaid
flowchart LR
    Q["질문"] --> R["대화·기억 읽기"]
    R --> B["토큰 한도에 맞춰 고르기"]
    B --> L["모델 · 도구 실행"]
    L --> A["답"]
    A --> T["턴 저장"]
    T --> E["기억 고르기 (모델)"]
    E --> C["확인 후 저장 (코드)"]
    C --> S["긴 대화 요약"]
    PG[("PostgreSQL<br/>conversations · turns · memories")]
    PG --> R
    T --> PG
    C --> PG
    S --> PG
```

## 기억의 종류

| 종류 | 저장 위치 | 예 |
|---|---|---|
| State | 실행 중인 프로그램 | 계획 단계, 방금 받은 도구 결과 |
| Short-term Memory | `turns`, `conversations.summary` | 앞에서 만든 일정, 아직 정하지 않은 숙소 |
| Semantic Memory | `memories` (`semantic`) | 주간 보고는 금요일 오전에 쓴다 |
| Episodic Memory | `memories` (`episodic`) | 10월 24일에 로그 보관 예외를 다시 신청했다 |
| Procedural Memory | `memories` (`procedural`) | 결재를 올리기 전에 팀장에게 메일로 먼저 알린다 |

## 기억 저장

답을 만든 뒤 사용자의 말과 비슷한 기존 기억을 모델에게 보여 주고 `add`, `update`, `delete`를 JSON으로 쓰게 한다. 비서의 답은 보여 주지 않는다. 답이 틀렸을 때 틀린 내용이 기억으로 남으면 다음 답에도 들어가기 때문이다. 질문마다 모델을 한 번 더 부르므로 그만큼 끝나는 시간이 늦어진다. 처음에는 고칠 기억의 번호를 모델이 쓰게 했는데, 관계없는 번호를 적어 다른 기억이 바뀌어서 코드가 유사도로 찾게 했다.

| 확인 | 처리 |
|---|---|
| 비밀번호, 주민등록번호, 카드번호 모양 | 모델에게 묻지 않고 거름 (낱말과 숫자 모양만 보므로 모두 막지는 못한다) |
| 고치거나 지울 기억 | 내용의 유사도가 0.65 이상인 것만 대상으로 함. 고칠 기억이 없으면 새로 넣고, 지울 기억이 없으면 거름 |
| 사용자가 말하지 않은 연도 | 올해로 고침 (있었던 일이 미래가 되면 작년) |
| 같은 내용의 기억 | 거름 |
| 한 번에 네 개 이상 | 세 개까지만 저장 |
| 내용이 바뀐 기억 | 새 행을 만들고 앞 행은 `superseded`로 남김 |
| 있었던 일 | 180일이 지나면 찾지 않음 |

사용자가 기억을 지우면 바뀌기 전 내용까지 실제로 지운다. 기억이 나온 대화의 원문은 남으므로, 대화까지 지우려면 `DELETE /chat/api/conversations/{id}`를 부른다. 실행 기록(`runs`, `llm_calls`)에도 프롬프트 원문이 남으므로, 기억에서 거른 비밀 값도 대화와 실행 기록에는 남는다.

## 컨텍스트 고르기

| 순서 | 내용 | 자리가 없을 때 |
|---|---|---|
| 1 | 규칙, 도구 정의, 질문 | 항상 넣음 |
| 2 | 앞 대화 요약 | 뺌 |
| 3 | 요약하지 않은 턴 (새것부터) | 오래된 턴을 빼고 답한 뒤 요약 |
| 4 | 질문과 비슷한 기억 | 뺌 |

첫 프롬프트는 Context Window(`LLM_NUM_CTX`)에서 답의 자리(`LLM_NUM_PREDICT`), 도구 결과의 자리(4,096), 여유(Context Window의 10분의 1)를 뺀 크기까지만 채운다. 도구 결과가 쌓여 한도를 넘으면 오래된 결과부터 앞 200자만 남긴다.

요약하지 않은 턴이 여섯 개를 넘거나 자리가 없어 빠진 턴이 생기면 최근 턴만 남기고 요약한다. `event:17` 같은 번호는 모델에게 맡기지 않고 코드가 요약 뒤에 붙인다. 원문은 `turns`에 그대로 남는다.

토큰 수는 글자 수에 비율을 곱해 어림하고, 모델이 돌려준 `prompt_eval_count`로 비율을 고친다. `steps/p5_context.py`로 확인했을 때 어림값이 실제보다 최대 7% 적어서 여유를 두었다. 한도를 넘긴 프롬프트는 Ollama가 오류 없이 앞부분을 잘랐고, 맨 앞에 둔 규칙을 모델이 지키지 못했다.

## 한계

- 기억 검색은 질문과 비슷한 문장을 찾는 방식이라, 말이 전혀 다르면 필요한 기억을 놓칠 수 있다. 기준은 `memory.MIN_SCORE`이고 `steps/p5_memory.py`의 유사도 표를 보고 정한다.
- 사용자는 `X-User` 헤더와 요청의 `user`로만 구분한다. 실습용이며 로그인은 없다.
- PostgreSQL에 붙지 못하면 기억 없이 답하고, 앞 대화는 4편처럼 프로그램 메모리에 둔다. Ollama 임베딩만 실패하면 대화는 저장하고 기억만 건너뛴다.

## 조회

```sql
SET search_path TO agent;
SELECT id, kind, status, content, used_count, created_at FROM memories WHERE user_id = 'jaehwi' ORDER BY id DESC;
SELECT id, left(question, 40), left(answer, 60) FROM turns WHERE conversation_id = '<id>' ORDER BY id;
SELECT summarized_upto, summary FROM conversations WHERE id = '<id>';
```
