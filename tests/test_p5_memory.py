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
    r = memory.apply_ops(store, "jaehwi", "주간 보고는 목요일에 써. 회의실 3층은 잊어 줘", ops)
    assert [d["op"] for d in r["done"]] == ["update"] and r["done"][0]["before"] == "주간 보고는 금요일 오전에 쓴다"
    assert [x["why"] for x in r["rejected"]] == ["비밀 값으로 보임", "지울 기억을 찾지 못함", "모르는 op 또는 kind"]
    assert "abcd1234" not in json.dumps(r, ensure_ascii=False)


@pytest.mark.parametrize("content, said, score, expected", [
    ("주간 보고는 목요일 오후에 작성한다", "주간 보고 쓰는 날은 이제 잊어 줘", 0.643, True),     # 실제 화면에서 지워지지 않은 말
    ("주간 보고는 목요일 오후에 작성한다", "주간 보고 양식은 잊어 줘", 0.643, False),
    ("워크샵 장소는 속초이다", "워크샵 버스 예약은 잊어 줘", 0.643, False),
    ("주간 보고는 목요일 오후에 작성한다", "주간 보고 쓰는 날은 이제 잊어 줘", 0.55, False),
    ("GPU 서버 구매 업무를 이서준이 담당하고 있다", "총무 이야기는 잊어 줘", 0.7, False),
])
def test_which_memory_to_forget(content, said, score, expected):
    assert memory.to_forget(memory.Memory(1, "semantic", content, score=score), said) is expected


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


def test_questions_never_change_memories(store):
    """실제 실행에서 묻기만 했는데 기억이 지워지거나, 말하지 않은 시각이 붙은 적이 있다."""
    store.add("jaehwi", "semantic", "주간 보고는 목요일 오후에 쓴다")
    bad = json.dumps({"ops": [{"op": "delete", "kind": "semantic", "content": "주간 보고는 목요일 오후에 쓴다"},
                              {"op": "update", "kind": "semantic", "content": "주간 보고는 목요일 오후 2시에 쓴다"}]}, ensure_ascii=False)
    for q in ("주간 보고는 언제 쓰면 돼?", "주간 보고 언제 쓰기로 했지", "주간 보고 날짜 알려 줘", "이번 메일만 영어로 써 줘"):
        llm = toolcall.ScriptedRaw([bad])
        assert memory.remember(store, llm, "jaehwi", q)["done"] == [] and llm.prompts == []
    r = memory.remember(store, toolcall.ScriptedRaw([bad]), "jaehwi", "주간 보고는 목요일 오후가 편해")
    assert r["done"] == [] and [x["why"] for x in r["rejected"]] == ["잊어 달라는 말이 없음", "사용자가 말하지 않은 숫자: 2"]
    assert [m["content"] for m in store.list("jaehwi")] == ["주간 보고는 목요일 오후에 쓴다"]


@pytest.mark.parametrize("text, kept", [
    ("앞으로 회의 요약은 세 줄 이내로 써 줘", "앞으로 회의 요약은 세 줄 이내로 써 줘"),
    ("GPU 서버 구매 건을 내가 맡고 있다는 건 이제 잊어 줘", "GPU 서버 구매 건을 내가 맡고 있다는 건 이제 잊어 줘"),
    ("회의는 언제나 10시야", "회의는 언제나 10시야"),
    ("며칠 전에 부산 출장 다녀왔어", "며칠 전에 부산 출장 다녀왔어"),
    ("본부장님은 보고서에 표가 있는 걸 좋아하세요", "본부장님은 보고서에 표가 있는 걸 좋아하세요"),
    ("예산이 얼마 안 남아서 GPU는 한 대만 사기로 했어", "예산이 얼마 안 남아서 GPU는 한 대만 사기로 했어"),
    ("이서준 책임이 뭐든 먼저 검토하기로 했어", "이서준 책임이 뭐든 먼저 검토하기로 했어"),
    ("박 팀장님은 아침 회의를 좋아하더라", "박 팀장님은 아침 회의를 좋아하더라"),
    ("발표는 누가 할지 어제 정했어", "발표는 누가 할지 어제 정했어"),
    ("워크샵 장소 확인 좀", ""), ("로그는 며칠 동안 보관해", ""), ("회식 장소가 어떻게 됐지", ""), ("회의가 몇 시인지 알아", ""),
    ("이재휘한테 내일 회의 늦는다고 메일 보내", ""), ("김하은한테 메일 써", ""), ("회의 4시로 옮겨", ""),
    ("나는 주간 보고를 금요일 오전에 써", "나는 주간 보고를 금요일 오전에 써"),
    ("바쁘니까 메일은 짧은 게 좋아", "바쁘니까 메일은 짧은 게 좋아"),
    ("워크샵은 속초로 정했어. 예산은 얼마가 좋을까?", "워크샵은 속초로 정했어."),
    ("회식 장소 잊어버렸는데 어디였지?", ""), ("오늘 일정 알려 줘", ""), ("내가 뭐라고 했더라", "")])
def test_only_statements_are_told(text, kept):
    assert memory.told(text) == kept


def test_similar_sentence_about_something_else_is_not_replaced(store):
    """실제 실행에서 총무 이야기가 GPU 담당 기억을 덮어썼다. 문장은 비슷하지만 무엇에 대한 말인지가 다르다."""
    store.add("jaehwi", "semantic", "GPU 서버 구매 건은 최하은이 담당한다")
    said = "고마워. 총무는 최하은이 맡기로 했어. 알고만 있어"
    r = memory.apply_ops(store, "jaehwi", said, [{"op": "update", "kind": "semantic", "content": "총무는 최하은이 담당한다"}])
    assert [d["op"] for d in r["done"]] == ["add"] and len(store.list("jaehwi")) == 2
    r = memory.apply_ops(store, "jaehwi", "총무 이야기는 잊어 줘", [{"op": "delete", "kind": "semantic", "content": "GPU 서버 구매 건은 최하은이 담당한다"}])
    assert r["done"] == [] and "지우지 않았습니다" in memory.note("총무 이야기는 잊어 줘", [])
    r = memory.apply_ops(store, "jaehwi", "GPU 서버 구매 건은 이서준이 맡기로 했어",
                         [{"op": "update", "kind": "semantic", "content": "GPU 서버 구매 건은 이서준이 담당한다)"}])
    assert [(d["op"], d["content"]) for d in r["done"]] == [("update", "GPU 서버 구매 건은 이서준이 담당한다")]


@pytest.mark.parametrize("before, said, merged, after", [
    ("이번 분기 회식 장소는 달빛식당이고 인원은 9명이다", "회식 장소가 강남 미소식당으로 바뀌었어", "이번 분기 회식 장소는 강남 미소식당이고 인원은 9명이다", None),
    ("워크샵 장소는 속초이고 예산은 1인당 13만 원이다", "워크샵은 강릉으로 옮기기로 했어", "워크샵 장소는 강릉이고 예산은 1인당 13만 원이다", None),
    ("워크샵 장소는 속초이다", "워크샵은 강릉으로 옮기기로 했어", "워크샵은 을지로 달빛식당에서 강릉으로 옮긴다", False),
    ("GPU 서버 구매 건은 최하은이 담당한다", "GPU 서버 구매는 이제 이서준이 맡게 됐어", "GPU 서버 구매 건은 이서준이 담당한다", None),
    ("GPU 서버 구매 건은 최하은이 담당한다", "GPU 서버 구매 담당자가 최하은에서 이서준으로 넘어갔어", "GPU 서버 구매 건은 이서준이 담당한다", None),
    ("회식 장소는 달빛식당이고 인원은 9명이다", "회식 장소 변경됐어. 강남 미소식당이야", "회식 장소는 강남 미소식당이고 인원은 9명이다", None),
    ("2026-12-29에 분기 회식 장소는 달빛식당이고 인원은 9명으로 정했다", "회식 인원이 12명으로 바뀌었어", "분기 회식 장소는 달빛식당이고 인원은 12명이다", None),
    ("2027-01-14에 판교 출장에 김도윤 선임과 함께 가기로 했다", "판교 출장 날짜가 1월 21일로 변경됐어", f"{memory.fix_year('2020-01-21', '1월 21일이야')}에 판교 출장에 김도윤 선임과 함께 가기로 했다", None),
    ("주간 보고는 금요일 오전에 작성한다", "주간 보고 쓰는 날이 목요일 오후로 바뀌었어", "주간 보고는 목요일 오후에 작성한다", None),
    ("주간 보고는 금요일 오전에 작성한다", "주간 보고 내는 요일이 목요일 오후로 바뀌었어", "주간 보고는 목요일 오전에 작성한다", False),
    ("워크샵 장소는 속초이고 예산은 1인당 13만 원이다", "워크샵 가는 곳이 강릉으로 바뀌었어", "워크샵 장소는 강릉이고 예산은 1인당 13만 원이다", None),
    ("워크샵 장소는 속초로 정해졌다", "워크샵 버스 예약은 이제 박지영이 맡기로 했어", "워크샵 장소는 박지영으로 정해졌다", False),
    ("탁구 동호회는 수요일 저녁 7시에 지하 1층에서 모인다", "탁구 동호회 모이는 곳이 옥상 라운지로 바뀌었어", "탁구 동호회는 수요일 저녁 7시에 옥상 라운지에서 모인다", None),
    ("워크샵 장소는 속초이고 예산은 1인당 13만 원이다", "이제 워크샵 준비는 끝났어", "워크샵 준비는 끝났다", False),
    ("회식 장소는 달빛식당이고 인원은 9명이다", "이번 회식은 이제 못 갈 것 같아", "회식은 못 간다", False),
    ("GPU 서버 구매 건은 최하은이 담당한다", "GPU 서버 구매는 이제 결재만 남았어", "GPU 서버 구매 건은 결재만 남았다", False)])
def test_change_keeps_what_did_not_change(store, monkeypatch, before, said, merged, after):
    monkeypatch.setattr(memory, "WORD_SCORE", 0.05)
    store.add("jaehwi", "semantic", before)
    llm = toolcall.ScriptedRaw([json.dumps({"content": merged, "ops": []}, ensure_ascii=False)] * 3)
    r = memory.remember(store, llm, "jaehwi", said)
    if after is False:                                       # 바꾸라는 말이 아니거나 합친 문장이 틀렸으면 옛 기억이 그대로 남는다
        assert [m["content"] for m in store.list("jaehwi")] == [before] and r["done"] == []
    else:
        assert [m["content"] for m in store.list("jaehwi")] == [merged] and r["done"][0]["before"] == before


def test_update_from_the_model_does_not_replace_another_subject(store):
    """change()가 고치지 않은 말을 모델이 update로 내서 워크샵 장소가 사라진 적이 있다. 다른 기억이 섞인 문장은 사용자의 말로 바꾼다."""
    store.add("jaehwi", "semantic", "워크샵 장소는 속초이고 예산은 1인당 13만 원이다")
    store.add("jaehwi", "semantic", "GPU 서버 구매 건은 최하은이 담당한다")
    said = "워크샵 버스 예약은 이제 박지영이 맡기로 했어"
    for c in ("워크샵 버스 예약 담당자가 박지영으로 변경되었다", "GPU 서버 구매 업무는 최하은이 담당하고, 워크샵 버스 예약은 박지영이 맡는다"):
        op = json.dumps({"content": "", "ops": [{"op": "update", "kind": "semantic", "content": c}]}, ensure_ascii=False)
        memory.remember(store, toolcall.ScriptedRaw([op] * 2), "jaehwi", said)
    left = [m["content"] for m in store.list("jaehwi")]
    assert "워크샵 장소는 속초이고 예산은 1인당 13만 원이다" in left and "GPU 서버 구매 건은 최하은이 담당한다" in left
    assert said in left and not any("최하은" in m and "박지영" in m for m in left)


def test_rejected_mail_is_not_remembered_as_sent(store):
    op = json.dumps({"ops": [{"op": "add", "kind": "episodic", "content": "이재휘에게 메일을 보냈다"}]}, ensure_ascii=False)
    r = memory.remember(store, toolcall.ScriptedRaw([op]), "jaehwi", "나는 이재휘한테 메일 보내려고 했어", wrote=True)
    assert r["done"] == [] and store.list("jaehwi") == []


def test_unanswered_question_is_asked_again_without_context():
    class R:
        def __init__(self, answer, tool_calls): self.answer, self.tool_calls = answer, tool_calls
    trip = memory.Memory(1, "semantic", "판교 출장은 김도윤 선임이랑 간다")
    job, ctx = runner.Job("j", "assistant", "", {}), context.Context(memories=[trip])
    ask = lambda first, second, c=ctx, q="GPU 서버 구매 품의 금액이 얼마야?": runner._ask_again_without_context(job, first, q, c, lambda: second)  # noqa: E731
    no, found = R("안내된 바가 없습니다.", 0), R("33,000,000원입니다.", 1)
    assert ask(no, found) is found
    assert ask(no, R("찾지 못했습니다.", 1)) is no and ask(no, R("3억 원입니다.", 0)) is no      # 도구로 찾은 답만 쓴다
    assert ask(R("하루 100,000원입니다 [POL-TRP#7].", 0), found) is found                  # 없는 번호를 달고 지어낸 답
    told = R("김도윤 선임과 갑니다 [mail:23].", 0)
    assert ask(told, found) is told                                                      # 기억으로 답한 것은 그대로
    assert ask(R("등록되어 있지 않습니다.", 0), found) is found
    assert ask(no, found, context.Context()) is no and ask(R("최하은입니다.", 0), found).answer == "최하은입니다."


def test_rejected_work_is_written_by_code():
    from chat_ui.agent import assistant
    ev = [{"type": "tool", "name": "create_event", "ok": True, "content": "사용자가 실행을 거절했습니다."}]
    assert "실행하지 않았습니다(create_event)" in assistant.guard_rejected("성공적으로 완료되었습니다.", ev)
    assert assistant.guard_rejected("답", []) == "답"


def test_failed_change_is_reported():
    said = "회식 장소가 미소식당으로 바뀌었어"
    assert "저장하지 못했습니다 (사용자가 말하지 않은 숫자: 7)" in memory.note(said, [], [{"why": "사용자가 말하지 않은 숫자: 7"}])
    assert memory.note(said, [], [{"why": "이미 있는 기억"}]) == "" and memory.note("고마워", [], []) == ""


def test_write_tools_are_removed_only_for_plain_statements():
    for t in ("주간 보고 쓰는 날이 목요일 오후로 바뀌었어", "법인카드 결재는 이제 한동호 본부장님이 하셔", "나는 주간 보고를 금요일 오전에 써",
              "총무는 최하은이 맡아", "영수증은 월말에 내면 돼"):
        assert memory.only_told(t), t
    for t in ("내일 10시 회의 잡아 줘", "김하은한테 메일 보내", "결재 1번 승인해", "메일 써", "초대해", "회의는 4시로 옮겨", "회의 지워", "통과시켜", "알려", "쓰자", "주간 보고는 언제 쓰지?", ""):
        assert not memory.only_told(t)


def test_answer_with_only_a_citation_is_written_again():
    from chat_ui.agent import assistant
    r = assistant.run("회식 장소가 어디였지?", toolcall.ScriptedRaw(["[mail:23]", "달빛식당입니다."]), lambda e: None, tool_list=[])
    assert r.answer == "달빛식당입니다."


def test_numbers_may_be_written_another_way():
    assert memory.made_up_numbers("요약은 3줄로 쓴다", "앞으로 요약은 세 줄로") == []
    assert memory.made_up_numbers("회의는 12시, 점심은 15시, 인원은 20명", "회의는 열두 시, 점심은 세 시, 인원은 스무 명") == []
    assert memory.made_up_numbers("15시, 10시 30분, 1,500,000원", "오후 세 시야. 10시 반이고 백오십만 원") == []
    assert memory.tidy("주간 보고는 목요일 오후 )에 쓴다") == "주간 보고는 목요일 오후에 쓴다"
    assert memory.fix_year("출시일은 2026-03-12이다", "출시일은 3월 12일이야", date(2026, 12, 29)) == "출시일은 2027-03-12이다"
    assert memory.fix_year("출시일은 2026-03-12이다", "출시일은 3월 12일로 정했어", date(2026, 12, 29)) == "출시일은 2027-03-12이다"
    for t in ("판교 출장 날짜가 1월 21일로 변경됐어", "판교 출장은 1월 21일이야", "출장이 1월 21일로 바뀌었어"):
        assert memory.fix_year("판교 출장은 2026-01-21이다", t, date(2026, 12, 29)) == "판교 출장은 2027-01-21이다"
    assert memory.made_up_numbers("예산은 130,000원이다", "예산은 1인당 13만 원") == []
    assert memory.made_up_numbers("2026-12-27에 회의했다", "어제 회의했어") == []


def test_year_made_up_by_the_model_is_fixed():
    today = date(2026, 12, 28)
    assert memory.fix_year("2023-10-24에 신청했다", "10월 24일에 신청했어", today) == "2026-10-24에 신청했다"
    assert memory.fix_year("2023년 10월 24일에 신청했다", "2023년 10월 24일에 신청했어", today).startswith("2023년")
    assert memory.fix_year("2026-01-05에 다녀왔다", "1월 5일에 다녀왔어", date(2027, 1, 2)).startswith("2026-01-05")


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
    assert "표로 정리한 보고서를 좋아한다" in c.ask("질문") and "event:17" in c.extra
    assert "위에 적힌 일을 먼저 할 일로 알려 준다" in c.ask("결재 전에 먼저 할 일이 있어?")      # 실제 실행에서 기억을 두고도 "없다"고 답했다
    assert context.build("질문", base="규칙").ask("질문") == "질문"


def test_hidden_tools_do_not_push_out_history_and_memories(store):
    """실제 실행에서 숨긴 Notion 도구까지 세는 바람에 기억과 앞 대화가 한 번도 들어가지 않은 적이 있다."""
    store.add("jaehwi", "semantic", "주간 보고는 목요일 오후에 쓴다")
    store.add_turn("jaehwi", "c1", "워크샵 장소는 속초야", "알겠습니다.")
    tools = [toolcall.Tool("find_events", "일정", {}, lambda: "", source="mcp:groupware"),
             toolcall.Tool("notion_page", "도" * 30000, {}, lambda: "", source="mcp:notion")]
    job = runner.Job("j", "assistant", "", {})
    pick = lambda q, skills: runner._prepare_context(job, store, q, "jaehwi", "이재휘", "c1", [], tools, True, True,  # noqa: E731
                                                     context.TokenCounter(), skills)[0]
    c = pick("주간 보고는 목요일 오후에 쓰지?", True)
    assert [t["user"] for t in c.history] == ["워크샵 장소는 속초야"] and "목요일 오후" in c.ask("질문")
    assert store.list("jaehwi")[0]["used_count"] == 1
    c = pick("주간 보고는 목요일 오후에 쓰지?", False)                          # Skill을 끄면 Notion 도구가 실제로 보인다
    assert c.memories == [] and store.list("jaehwi")[0]["used_count"] == 1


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
    llm = toolcall.ScriptedRaw(["세 줄 요약입니다."])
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

    llm = toolcall.ScriptedRaw(["요약을 보고 답합니다 [event:0]."])
    v = ask(service, llm, "처음에 만든 일정은?", "c1")
    assert "[앞 대화 요약]" in llm.prompts[0] and "질문 0" not in llm.prompts[0]
    assert "⚠" not in v["result"]["final_answer"]              # 요약에 남은 번호는 근거로 쓸 수 있다


def test_answer_is_returned_even_if_memory_fails(service, store, monkeypatch):
    monkeypatch.setattr(store, "embed", lambda texts: 1 / 0)
    v = ask(service, toolcall.ScriptedRaw(["그래도 답합니다."]), "질문", "c9")
    assert v["result"]["final_answer"] == "그래도 답합니다."
    warn = [e for e in v["events"] if e.get("node") == "memory" and "경고" in (e.get("state") or {})]
    assert len(warn) == 2 and len(store.turns("jaehwi", "c9")) == 1
