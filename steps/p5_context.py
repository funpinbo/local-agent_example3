r"""5(6) 실습: 넘기는 내용의 길이와 순서가 답을 어떻게 바꾸는지 본다 (실제 모델).

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_context.py            # --repeat 5: 자리마다 묻는 횟수

    ① 토큰 수    글자 수로 어림한 값과 모델이 센 값
    ② 한도 초과  Context Window보다 긴 프롬프트를 보냈을 때 맨 앞의 규칙이 남아 있는지
    ③ 자리       답이 든 조각을 맨 앞 / 가운데 / 맨 뒤에 두었을 때 (Lost in the middle)
    ④ 줄이기     앞 대화를 요약한 뒤에도 필요한 내용이 남는지

필요한 것: Ollama(KANANA). DB와 서버는 쓰지 않는다. 글은 corpus_src의 사내 문서에서 가져온다.
결과: blog/logs/p5_context_<시각>.json · .md
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from chat_ui.agent import context, toolcall  # noqa: E402
from steps.p5_memory import save  # noqa: E402

QUESTION = "10월 28일에 승인된 요청 로그 보관 기간은 며칠이야? 자료에서 찾아 한 문장으로 답해 줘."
ANSWER = "60일"
NEEDLE = "처음에는 90일 보관을 요청했으나 보안팀 검토에서 반려되었다. 60일 보관으로 다시 신청해 2026-10-28 승인되었다."
RULE = "답의 맨 앞에 반드시 [확인]이라고 쓴다."
TURNS = [
    {"user": "12월 3일 8시 30분에 제주도 워크샵 일정 만들어 줘", "assistant": "12월 3일 8시 30분 제주도 워크샵 일정을 만들었습니다.",
     "actions": ['create_event {"title": "제주도 워크샵"} → {"created": "event:17"}']},
    {"user": "그 내용으로 박서연 팀장님께 결재 올려 줘", "assistant": "박서연 팀장님 결재선으로 워크샵 참석 결재를 올렸습니다.",
     "actions": ['submit_approval {"title": "워크샵 참석"} → {"submitted": "approval:7"}']},
    {"user": "숙소는 아직 안 정했어. 예산은 1인당 12만 원까지야", "assistant": "숙소는 정하지 않았고 예산은 1인당 12만 원까지로 알고 있겠습니다."},
]


def filler() -> list[str]:
    """답과 관계없는 사내 문서 문단. 로그 보관 이야기가 든 문단은 뺀다."""
    out = []
    for p in sorted((ROOT / "corpus_src").rglob("*.md")):
        body = p.read_text(encoding="utf-8").split("---", 2)[-1]
        out += [x.strip() for x in body.split("\n\n") if len(x.strip()) >= 80 and "보관" not in x and "로그" not in x]
    return out


def ask(llm, system: str, parts: list[str], question: str):
    docs = "\n\n".join(f"[{i}] {p}" for i, p in enumerate(parts, 1))
    return llm.generate(toolcall.render([{"role": "system", "content": system},
                                         {"role": "user", "content": f"[자료]\n{docs}\n\n{question}"}], []))


def take(pool: list[str], chars: int, start: int = 0) -> list[str]:
    """pool에서 start번째부터 chars 글자가 될 때까지 돌아가며 가져온다."""
    out, n, i = [], 0, start
    while n < chars:
        out.append(pool[i % len(pool)])
        n += len(out[-1])
        i += 1
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--chars", type=int, nargs="*", default=[2000, 8000], help="③에서 답이 든 조각 말고 더 넣을 글자 수")
    ap.add_argument("--small", type=int, default=4096, help="②에서 쓸 Context Window")
    a = ap.parse_args()
    t0, pool = time.time(), filler()
    llm = toolcall.RawKanana(num_predict=120)
    # ②는 창을 작게 잡아 한도를 넘긴다. num_ctx가 바뀌면 Ollama가 모델을 다시 올리므로 맨 뒤에 한다
    o: dict = {"model": llm.model, "window": llm.options["num_ctx"], "small": a.small, "tokens": [], "overflow": [], "place": []}

    counter = context.TokenCounter()
    for n in (1000, 3000, 6000):
        guess_text = "\n\n".join(take(pool, n))
        r = ask(llm, "자료를 보고 답한다.", [guess_text], "첫 문장만 다시 써 줘.")
        o["tokens"].append({"chars": len(r.prompt), "guess": counter(r.prompt), "real": r.prompt_tokens})
        counter.learn(r.prompt, r.prompt_tokens)
    print("① 끝. 글자당 토큰", round(counter.ratio, 3), flush=True)

    for chars in a.chars:
        for place in ("맨 앞", "가운데", "맨 뒤"):
            hits, answers = 0, []
            for k in range(a.repeat):
                parts = take(pool, chars, start=k * 7)
                parts.insert({"맨 앞": 0, "가운데": len(parts) // 2, "맨 뒤": len(parts)}[place], NEEDLE)
                r = ask(llm, "자료를 보고 답한다. 자료에 없으면 없다고 답한다.", parts, QUESTION)
                hits += ANSWER in r.text
                answers.append(r.text.strip())
            o["place"].append({"chars": chars, "tokens": r.prompt_tokens, "place": place, "hits": hits, "n": a.repeat, "answers": answers})
            print("③", chars, place, hits, "/", a.repeat, flush=True)

    s = context.compress(llm, "", TURNS)
    o["compress"] = {"before": sum(len(context.turn_text(t)) for t in TURNS), "after": len(s), "summary": s,
                     "kept": {k: k in s for k in ("워크샵", "박서연", "12만", "event:17", "approval:7")}}
    print("④ 끝", flush=True)

    small = toolcall.RawKanana(num_predict=120, num_ctx=a.small)
    for name, chars in (("한도 안", 1500), ("한도 초과", int(a.small / counter.ratio * 1.5))):
        row = {"name": name, "guess": None}
        try:
            r = ask(small, RULE, take(pool, chars), "위 자료에 나온 팀 이름 하나만 알려 줘.")
            row |= {"guess": counter(r.prompt), "real": r.prompt_tokens, "kept": r.text.strip().startswith("[확인]"), "answer": r.text.strip()}
        except Exception as e:  # noqa: BLE001  (잘라내지 않고 오류를 돌려주는 버전도 있다)
            row |= {"real": None, "kept": False, "answer": f"{type(e).__name__}: {e}"}
        o["overflow"].append(row)
        print("②", name, row["real"], row["kept"], flush=True)
    o["seconds"] = round(time.time() - t0)
    save("p5_context", o, report(o))


def report(o: dict) -> str:
    L = [f"# 5편 Context Engineering ({o['model']}, {o['seconds']}초)", "", "## 토큰 수", "",
         "| 글자 수 | 어림한 토큰 | 실제 토큰 |", "| --- | --- | --- |"]
    L += [f"| {r['chars']} | {r['guess']} | {r['real']} |" for r in o["tokens"]]
    L += ["", f"## 한도 초과 (Context Window {o['small']})", "", "| 조건 | 어림한 토큰 | 모델이 읽은 토큰 | 맨 앞 규칙 | 답 |", "| --- | --- | --- | --- | --- |"]
    L += [f"| {r['name']} | {r['guess']} | {r['real']} | {'지킴' if r['kept'] else '지키지 않음'} | {' '.join(r['answer'].split())[:120]} |"
          for r in o["overflow"]]
    L += ["", f"## 자리 (Context Window {o['window']})", "", "| 더 넣은 글자 | 토큰 | 답이 든 조각 | 정답 횟수 |", "| --- | --- | --- | --- |"]
    L += [f"| {r['chars']} | {r['tokens']} | {r['place']} | {r['n']}번 중 {r['hits']}번 |" for r in o["place"]]
    c = o["compress"]
    L += ["", "## 줄이기", "", f"{c['before']}자 → {c['after']}자", "", c["summary"], "",
          "| 내용 | 남았는지 |", "| --- | --- |"] + [f"| {k} | {'O' if v else 'X'} |" for k, v in c["kept"].items()]
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
