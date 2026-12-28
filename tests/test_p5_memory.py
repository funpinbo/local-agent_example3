"""5편 Agent Memory와 Context Engineering. 가짜 모델·가짜 임베더, PostgreSQL 임시 스키마."""

import json
import uuid
from datetime import date

import pytest
from fastapi.testclient import TestClient

from chat_ui import runner
from chat_ui.agent import context, memory, runlog, toolcall
from etl.embed import FakeEmbedder
from infra.groupware import db


@pytest.fixture()
def store():
    schema = f"agent_test_{uuid.uuid4().hex[:10]}"
    s = memory.MemoryStore(FakeEmbedder(), schema=schema)
    yield s
    s.close()
    db.drop_schema(runlog.DSN, schema)


# ---------------------------------------------------------------- 저장과 찾기

def test_conversation_is_kept_per_user(store):
    store.add_turn("jaehwi", "c1", "일정 만들어 줘", "만들었습니다", ["create_event → event:17"])
    store.add_turn("haeun", "c1", "다른 사람의 질문", "답")
    turns = store.turns("jaehwi", "c1")
    assert [t["user"] for t in turns] == ["일정 만들어 줘"] and turns[0]["actions"] == ["create_event → event:17"]
    assert store.delete_conversation("jaehwi", "c1") and store.turns("jaehwi", "c1") == []
    assert len(store.turns("haeun", "c1")) == 1


def test_search_skips_other_users_old_and_expired(store):
    old = store.add("jaehwi", "semantic", "주간 보고는 금요일 오전에 쓴다")
    new = store.add("jaehwi", "semantic", "주간 보고는 목요일 오후에 쓴다", replaces=old)
    store.add("haeun", "semantic", "주간 보고는 월요일에 쓴다")
    gone = store.add("jaehwi", "episodic", "주간 보고 양식을 바꿨다")
    with store.db.tx() as c:
        c.execute("UPDATE memories SET expires_at=localtimestamp - interval '1 day' WHERE id=%s", (gone,))
    assert [m.id for m in store.search("jaehwi", "주간 보고는 언제 쓰지", min_score=0.1)] == [new]
    assert {m["id"]: m["status"] for m in store.list("jaehwi", include_old=True)}[old] == "superseded"
    assert store.purge_expired() == 1


def test_forget_removes_previous_versions_too(store):
    a = store.add("jaehwi", "semantic", "점심은 구내식당에서 먹는다")
    b = store.add("jaehwi", "semantic", "점심은 도시락을 먹는다", replaces=a)
    assert not store.forget("haeun", b)                      # 다른 사용자의 기억은 지울 수 없다
    assert store.forget("jaehwi", b) and store.list("jaehwi", include_old=True) == []
    with pytest.raises(KeyError):
        store.add("jaehwi", "semantic", "없는 기억을 고친다", replaces=999)


# ---------------------------------------------------------------- 모델이 고른 것 확인하기

def test_code_checks_what_the_model_picked(store):
    store.add("jaehwi", "semantic", "주간 보고는 금요일 오전에 쓴다")
    store.add("jaehwi", "procedural", "결재를 올리기 전에 팀장님께 메일로 알린다")
    ops = [{"op": "update", "kind": "semantic", "content": "주간 보고는 목요일 오전에 쓴다"},
           {"op": "delete", "kind": "semantic", "content": "서버 비밀번호는 abcd1234이다"},
           {"op": "delete", "kind": "semantic", "content": "회의실은 3층을 쓴다"},
           {"op": "add", "kind": "잡담", "content": "날씨가 좋다"}]
    r = memory.apply_ops(store, "jaehwi", "질문", ops)
    assert [d["op"] for d in r["done"]] == ["update"] and r["done"][0]["before"] == "주간 보고는 금요일 오전에 쓴다"
    assert [x["why"] for x in r["rejected"]] == ["비밀 값으로 보임", "지울 기억을 찾지 못함", "모르는 op 또는 kind"]
    assert "abcd1234" not in json.dumps(r, ensure_ascii=False)


def test_update_does_not_replace_an_unrelated_memory(store):
    """실제 실행에서 KANANA가 새로 있었던 일을 update로 내서 결재 방법이 지워진 적이 있다."""
    store.add("jaehwi", "procedural", "결재를 올리기 전에 팀장님께 메일로 알린다")
    r = memory.apply_ops(store, "jaehwi", "10월 24일에 로그 보관 예외를 다시 신청했어",
                         [{"op": "update", "kind": "episodic", "content": "로그 보관 예외를 다시 신청했다"}])
    assert [d["op"] for d in r["done"]] == ["add"] and len(store.list("jaehwi")) == 2


def test_secret_is_not_even_sent_to_the_model(store):
    llm, events = toolcall.ScriptedRaw([]), []
    r = memory.remember(store, llm, "jaehwi", "서버 접속 비밀번호는 abcd1234야 기억해 둬", emit=events.append)
    assert r["done"] == [] and llm.prompts == [] and "abcd1234" not in json.dumps(events, ensure_ascii=False)


def test_year_made_up_by_the_model_is_fixed():
    today = date(2026, 12, 28)
    assert memory.fix_year("2023-10-24에 신청했다", "10월 24일에 신청했어", "episodic", today) == "2026-10-24에 신청했다"
    assert memory.fix_year("2023년 10월 24일에 신청했다", "2023년 10월 24일에 신청했어", "episodic", today).startswith("2023년")
    assert memory.fix_year("2026-01-05에 다녀왔다", "1월 5일에 다녀왔어", "episodic", date(2027, 1, 2)).startswith("2026-01-05")


def test_only_the_users_words_are_shown_and_broken_json_is_ignored(store):
    llm = toolcall.ScriptedRaw(["{깨진 JSON"])
    assert memory.remember(store, llm, "jaehwi", "앞으로 보고서는 표로 정리해 줘") == {"done": [], "rejected": []}
    assert "앞으로 보고서는 표로 정리해 줘" in llm.prompts[0]


# ---------------------------------------------------------------- 토큰 한도

def one(text):
    return len(text)                                         # 글자 하나 = 토큰 하나로 세면 계산이 보인다


def turn(i, n=100):
    return {"id": i, "user": f"질문{i}", "assistant": "답" * n, "actions": [f"create_event → event:{i}"]}


def test_newest_turns_go_in_first_and_the_rest_are_reported():
    b = context.Budget(window=1000 + context.MARGIN, output=200, tool_results=300)       # 첫 프롬프트는 500까지
    c = context.build("지금 질문", base="규" * 100, tools_text="도" * 50, history=[turn(i) for i in range(1, 6)], budget=b, count=one)
    assert [t["id"] for t in c.history] == [4, 5] and [t["id"] for t in c.dropped] == [1, 2, 3]
    assert c.tokens <= b.start_limit


def test_summary_and_memories_are_placed_in_the_system_prompt():
    m = memory.Memory(1, "semantic", "표로 정리한 보고서를 좋아한다", "2026-12-28T10:00:00")
    c = context.build("질문", base="규칙", summary="워크샵 일정을 만들었다\n번호: event:17", memories=[m])
    assert "표로 정리한 보고서를 좋아한다" in c.extra and "event:17" in c.extra
    assert context.build("질문", base="규칙").extra == ""


def test_token_counter_follows_real_counts():
    c = context.TokenCounter(ratio=0.6)
    c.learn("가" * 1000, 700)
    c.learn("가" * 1000, 500)
    c.learn("가" * 1000, 3)                                  # 캐시된 부분을 뺀 수는 쓰지 않는다
    assert c("가" * 100) == 71


def test_compress_keeps_ids_that_the_model_left_out():
    llm = toolcall.ScriptedRaw(["워크샵 일정을 만들었다.", "결재도 올렸다."])
    first = context.compress(llm, "", [turn(17)])
    second = context.compress(llm, first, [turn(18)])
    assert first.endswith("번호: event:17") and second == "결재도 올렸다.\n번호: event:17, event:18"
    assert "번호: event:17" not in llm.prompts[1]


def test_old_tool_results_are_shortened_but_not_the_last():
    seen = []
    fit = context.shrink_tool_results(5000, one, seen.append)
    msgs = [{"role": "system", "content": "규칙"}, {"role": "user", "content": "질문"},
            {"role": "tool", "content": "가" * 3000}, {"role": "tool", "content": "나" * 3000}]
    fit(msgs, [])
    assert len(msgs[2]["content"]) < 300 and msgs[3]["content"] == "나" * 3000
    assert seen[0]["state"]["줄인 도구 결과"] == 1


# ---------------------------------------------------------------- 비서 서버

@pytest.fixture()
def service(store, monkeypatch):
    log = runlog.RunLog(runlog.DSN, store.db.schema)
    runlog.set_default(log)
    memory.set_default(store)
    monkeypatch.setattr(memory, "MIN_SCORE", 0.1)
    monkeypatch.setattr(memory.MemoryStore.search, "__defaults__", (5, 0.1, True))
    monkeypatch.setattr(runner, "_counter", None)
    from chat_ui.server import create
    with TestClient(create(connect_msdf=False)) as c:
        yield c
    runner.set_raw_llm(None)
    memory.set_default(None)
    runlog.set_default(None)
    log.close()


def ask(c, llm, text, conversation, **kw):
    from tests.test_chat_ui import wait
    runner.set_raw_llm(llm)
    j = c.post("/chat/api/run", json={"key": "assistant", "text": text, "stage": "1", "memory": "on", "context": "on",
                                      "user": "jaehwi", "conversation": conversation, **kw}).json()
    v = wait(c, j["id"])
    assert v["status"] == "done", v["error"]
    return v


def test_memory_reaches_a_new_conversation(service, store):
    pick = json.dumps({"ops": [{"op": "add", "kind": "procedural", "content": "회의 요약은 세 줄로 쓴다"}]}, ensure_ascii=False)
    ask(service, toolcall.ScriptedRaw(["알겠습니다.", pick]), "앞으로 회의 요약은 세 줄로 써 줘", "c1")
    llm = toolcall.ScriptedRaw(["세 줄 요약입니다.", '{"ops": []}'])
    ask(service, llm, "회의 요약 해 줘", "c2")
    assert "회의 요약은 세 줄로 쓴다" in llm.prompts[0]
    assert "앞으로 회의 요약은 세 줄로 써 줘" not in llm.prompts[0]          # 다른 대화의 원문은 넘기지 않는다

    h = {"X-User": "jaehwi"}
    ms = service.get("/chat/api/memories", headers=h).json()["memories"]
    assert [m["content"] for m in ms] == ["회의 요약은 세 줄로 쓴다"] and ms[0]["source_turn"]
    assert service.delete(f"/chat/api/memories/{ms[0]['id']}", headers={"X-User": "haeun"}).status_code == 404
    assert service.delete(f"/chat/api/memories/{ms[0]['id']}", headers=h).json()["memories"] == []


def test_conversation_survives_restart_and_long_talk_is_summarized(service, store):
    for i in range(context.SUMMARY_TRIGGER + 1):
        store.add_turn("jaehwi", "c1", f"질문 {i}", f"답 {i}", [f"create_event → event:{i}"])
    runner.CONVERSATIONS.clear()                             # 서버를 껐다 켠 것과 같다
    llm = toolcall.ScriptedRaw(["답입니다.", '{"ops": []}', "앞에서 일정 다섯 개를 만들었다."])
    ask(service, llm, "이어서 질문", "c1")
    assert "질문 0" in llm.prompts[0]
    summary, upto = store.summary("jaehwi", "c1")
    assert summary.startswith("앞에서 일정 다섯 개를 만들었다.") and "event:0" in summary
    assert len(store.turns("jaehwi", "c1", upto)) == context.KEEP_TURNS + 1

    llm = toolcall.ScriptedRaw(["요약을 보고 답합니다 [event:0].", '{"ops": []}'])
    v = ask(service, llm, "처음에 만든 일정은?", "c1")
    assert "[앞 대화 요약]" in llm.prompts[0] and "질문 0" not in llm.prompts[0]
    assert "⚠" not in v["result"]["final_answer"]              # 요약에 남은 번호는 근거로 쓸 수 있다


def test_answer_is_returned_even_if_memory_fails(service, store, monkeypatch):
    monkeypatch.setattr(store, "embed", lambda texts: 1 / 0)
    v = ask(service, toolcall.ScriptedRaw(["그래도 답합니다."]), "질문", "c9")
    assert v["result"]["final_answer"] == "그래도 답합니다."
    warn = [e for e in v["events"] if e.get("node") == "memory" and "경고" in (e.get("state") or {})]
    assert len(warn) == 2 and len(store.turns("jaehwi", "c9")) == 1
