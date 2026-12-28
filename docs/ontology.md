# 온톨로지와 지식 그래프 (5편)

기준 파일은 `kg/ontology.yaml` 하나다. 여기서 DB 표(`kg.class`, `kg.property`), OWL·SHACL 파일(`kg/export.py`), LLM 추출기의 JSON 스키마가 나온다.

## 클래스 (29개)

```
Thing
├─ Agent ─ Person · Organization ─ Team · Vendor
├─ Document ─ Policy · OperationDoc · IncidentReport · MeetingMinutes · Quotation · PurchaseProposal · Report · Form · Guide
├─ Clause
├─ Asset ─ Server · Service · Equipment
├─ Happening ─ Incident · Meeting · Trip
└─ Decision · ActionItem · Approval · Offer
```

문서(파일)와 그 문서가 다루는 일을 나눈다: `IncidentReport`(장애 보고서) ≠ `Incident`(장애), `MeetingMinutes`(회의록) ≠ `Meeting`(회의). 그래야 "보고서가 두 개인 장애", "회의록이 없는 회의(그룹웨어 일정만)"를 그릴 수 있다.

## 관계 (32개)와 제약

| 묶음 | 관계 | 제약 |
|---|---|---|
| 조직 | `memberOf` Person→Team | functional, min 1 |
| | `partOf` Team→Organization | functional, transitive, acyclic |
| | `heads` Person→Team | inverse functional |
| 문서 | `authoredBy` Document→Agent | min 1 |
| | `ownedBy` Document→Team | functional, min 1 |
| | `supersedes` Document→Document | functional, inverse functional, acyclic, 역관계 `supersededBy` |
| | `references` Document→Document·Clause, `basedOn` …→Clause, `hasClause` Policy→Clause | |
| | `describes` Document→Happening ⊃ `reportsOn` IncidentReport→Incident, `records` MeetingMinutes→Meeting | 하위 속성 |
| 장애 | `affects` Incident→Asset (min 1), `similarTo` Incident↔Incident (symmetric) | |
| 회의 | `organizer`, `invitee`(일정), `attendee`(회의록), `decidedIn`, `actionOf`, `assignedTo`, `concerns`, `ledTo`(acyclic) | |
| 구매·결재 | `offeredBy`, `listedIn`, `selects`, `requestedBy`, `drafter`, `approver`(엣지 속성 seq·decision·comment·decided_at), `approvalOf` | |

`invitee`와 `attendee`를 나눈 이유: 10/15 주간 회의는 그룹웨어 일정에 이재휘가 초대되어 있지만 회의록에는 출장으로 빠졌다(그래프 질문 g09).

## DB가 지키는 규칙 (`infra/db/migrations/kg/001_init.sql`)

| 규칙 | 검사 위치 | 위반 시 |
|---|---|---|
| 클래스의 필수 속성·허용 값·정수 | `entity` 트리거 | 쓰기 거부 |
| 도메인·레인지 (상위 클래스 포함, 재귀 CTE) | `edge` 트리거 | 쓰기 거부 |
| functional / inverse functional | `edge` 트리거 | 쓰기 거부 |
| acyclic (자기에게 돌아오는 경로) | `edge` 트리거 (재귀 CTE) | 쓰기 거부 |
| symmetric | `edge` 트리거 | 반대 방향이 있으면 건너뜀, 근거는 그쪽에 |
| min 개수, 근거 없는 엣지, 떨어진 엔티티 | `v_violations` 뷰 | 품질 검사 보고 |

넣는 순서에 따라 잠깐 어길 수 있는 규칙(min)은 트리거가 아니라 뷰로 본다.

## 질의 함수

| 함수 | 용도 |
|---|---|
| `follow(시작, 관계, 깊이)` | 한 관계(하위 관계 포함)를 따라 내려가기: `follow('team:AI플랫폼팀','partOf')` |
| `latest_version(문서)` | `supersededBy`를 끝까지: `latest_version('doc:OPS-03')` → `doc:OPS-03v2` |
| `neighborhood(시작, 깊이)` | 방향 상관없이 이웃과 경로 (`^관계`는 거꾸로 걸은 것) — GraphRAG 부분 그래프 |
| `paths(a, b, 깊이)` | 두 엔티티를 잇는 가장 짧은 경로들 |
| `edge_all` 뷰 | 역관계·대칭·거꾸로 걷기를 펼친 엣지 |

Apache AGE(Cypher)로 같은 것을 쓰면 `MATCH p = shortestPath((a)-[*..4]-(b))` 정도인데, 이 규모(엔티티 200개 안팎)에서는 재귀 CTE로 충분하고 새 확장을 올리지 않아도 된다. 대신 경로 질의를 직접 써야 한다.

## 정답 그래프와 평가

- `kg/gold.yaml`: 문서를 읽고 적은 사실 386개 (엔티티 182개). `~`를 붙인 14개는 글에 직접 적히지 않은 관계(읽는 사람이 잇는 것).
- `python -m kg.evaluate --schema kg`: 관계별 정밀도·재현율, 출처별(문서 내용 / 그룹웨어 / 문서 대장 / 글에 없는 관계) 재현율.
- `kg/questions.yaml`: 그래프 질문 10개. 정답 그래프에서는 모두 맞고(테스트), ETL 그래프에서는 `needs: llm`인 3개가 규칙만으로 틀린다.

## 표준 형식으로 내보내기

```powershell
.\.venv\Scripts\python.exe -m kg.export              # 정답 그래프 → kg/out/ontology.ttl, shapes.ttl, gold.ttl + SHACL 검사
.\.venv\Scripts\python.exe -m kg.export --schema kg  # 적재한 그래프 → kg/out/data.ttl
```

`ontology.ttl`은 Protégé로 열 수 있다. DB 트리거·뷰와 SHACL이 같은 위반을 잡는지 테스트가 확인한다(`test_shacl_agrees_with_db`).
