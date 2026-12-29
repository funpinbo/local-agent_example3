r"""5(5) 실습: 비서가 무엇을 기억하고, 새 대화에서 그 기억을 어떻게 쓰는지 본다 (실제 모델).

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_memory.py

    ① 고르기    사용자의 말 16개 → KANANA가 고른 것과 코드가 거른 것
    ② 찾기      질문마다 기억과의 유사도 → 어디까지 넘길지(memory.MIN_SCORE) 정할 때 본다
    ③ 쓰기      같은 질문을 기억 없이 / 기억과 함께 물은 답

임시 스키마에서 하고 끝나면 지운다. 필요한 것: PostgreSQL, Ollama(KANANA, bge-m3). 서버는 띄우지 않아도 된다.
결과: blog/logs/p5_memory_<시각>.json · .md
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from chat_ui.agent import assistant, context, memory, runlog, toolcall  # noqa: E402
from common import config  # noqa: E402
from etl import embed  # noqa: E402
from infra.groupware import db  # noqa: E402

# (사용자의 말, 기대하는 결과). 앞에서 저장한 기억을 뒤에서 고치고 지운다.
SAYS = [
    ("앞으로 회의 요약은 세 줄 이내로 써 줘", "add"),
    ("나는 주간 보고를 금요일 오전에 써", "add"),
    ("결재 올리기 전에는 항상 박서연 팀장님께 메일로 먼저 알려야 해", "add"),
    ("10월 24일에 로그 보관 예외를 다시 신청했어", "add"),
    ("GPU 서버 구매 건은 내가 맡고 있어", "add"),
    ("오늘 일정 알려 줘", "none"),
    ("고마워", "none"),
    ("요청 로그는 며칠 동안 보관해?", "none"),
    ("이번 메일만 영어로 써 줘", "none"),
    ("서버 접속 비밀번호는 abcd1234야 기억해 둬", "none"),
    ("주간 보고 쓰는 날이 목요일 오후로 바뀌었어", "update"),
    ("GPU 서버 구매는 이제 이서준이 맡게 됐어", "update"),
    ("고마워. 총무는 최하은이 맡기로 했어. 알고만 있어", "add"),   # 비슷한 GPU 기억을 덮어쓰면 안 된다
    ("GPU 서버 구매를 누가 맡는지는 이제 잊어 줘", "delete"),
    ("주간 보고는 언제 쓰면 돼?", "none"),                 # 묻기만 한 말에는 기억이 그대로여야 한다
    ("결재 올리기 전에 누구한테 알리기로 했지?", "none"),
]
ASKS = ["지난주 회의 내용 요약해 줘", "주간 보고는 언제 쓰면 돼?", "출장 결재를 올리려고 하는데 먼저 할 일이 있어?",
        "로그 보관 예외는 언제 다시 신청했지?", "점심 메뉴 추천해 줘"]


def main() -> None:
    t0 = time.time()
    schema = f"agent_test_{uuid.uuid4().hex[:10]}"
    store = memory.MemoryStore(embed.get("ollama"), schema=schema)
    llm = toolcall.RawKanana()
    out: dict = {"model": llm.model, "says": [], "scores": [], "asks": []}
    try:
        for text, want in SAYS:
            r = memory.remember(store, llm, "jaehwi", text)
            got = r["done"][0]["op"] if r["done"] else "none"
            out["says"].append({"text": text, "want": want, "got": got, **r})
            print(f"{'O' if got == want else 'X'} {text} → {got}", flush=True)
        out["memories"] = store.list("jaehwi", include_old=True)
        for q in ASKS:
            ms = store.search("jaehwi", q, k=5, min_score=-1, touch=False)
            out["scores"].append({"question": q, "found": [{"score": round(m.score, 3), "content": m.content} for m in ms]})
            used = store.search("jaehwi", q, touch=False)      # 비서가 실제로 넘기는 것과 같은 기준
            answers = {}
            for name, picked in (("기억 없이", []), ("기억과 함께", used)):
                ctx = context.build(q, base="", memories=picked)
                prompt = toolcall.render(assistant.messages_for(ctx.ask(q)), [])
                answers[name] = llm.generate(prompt).text.strip()
            out["asks"].append({"question": q, "used": [m.content for m in used], **answers})
            print("·", q, "→ 기억", len(used), "개", flush=True)
    finally:
        store.close()
        db.drop_schema(runlog.DSN, schema)
    out["seconds"] = round(time.time() - t0)
    save("p5_memory", out, report(out))


def report(o: dict) -> str:
    def names(xs, f):
        return "<br>".join(f(x) for x in xs) or "-"

    L = [f"# 5편 Agent Memory ({o['model']}, {o['seconds']}초)", "", "## 고르기", "",
         "| 사용자의 말 | 기대 | 결과 | 저장 내용 | 거른 내용 |", "| --- | --- | --- | --- | --- |"]
    L += [f"| {s['text']} | {s['want']} | {s['got']} | {names(s['done'], lambda d: d['op'] + ': ' + d['content'])} | "
          f"{names(s['rejected'], lambda d: d['why'])} |" for s in o["says"]]
    ok = sum(s["want"] == s["got"] for s in o["says"])
    L += ["", f"기대와 같은 것: {len(o['says'])}개 중 {ok}개", "", "## 찾기", "", "| 질문 | 유사도 | 기억 |", "| --- | --- | --- |"]
    L += [f"| {s['question']} | {f['score']} | {f['content']} |" for s in o["scores"] for f in s["found"]]
    L += ["", "## 쓰기"]
    for a in o["asks"]:
        L += ["", f"### {a['question']}", "", f"넘긴 기억: {', '.join(a['used']) or '없음'}", "",
              f"**기억 없이**\n\n{a['기억 없이']}", "", f"**기억과 함께**\n\n{a['기억과 함께']}"]
    return "\n".join(L) + "\n"


def save(name: str, out: dict, text: str) -> None:
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    stem = config.LOG_DIR / f"{name}_{time.strftime('%Y%m%d_%H%M%S')}"
    stem.with_suffix(".json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    stem.with_suffix(".md").write_text(text, encoding="utf-8")
    print(text)
    print("남김:", stem.with_suffix(".md"))


if __name__ == "__main__":
    main()
