"""Context Engineering (5편). 모델에게 넘길 내용을 토큰 한도 안에서 고른다.

Context Window에는 규칙, 도구 정의, 기억, 앞 대화, 질문, 도구 결과, 그리고 모델이 쓸 답까지 모두 들어간다.
한도를 넘기면 Ollama가 오류 없이 프롬프트의 앞부분을 잘라서 규칙이 먼저 사라진다(steps/p5_context.py ②).
그래서 넘기 전에 무엇을 뺄지 코드가 정한다.

    1. 반드시 넣기   규칙, 도구 정의, 질문
    2. 남으면 넣기   앞 대화의 요약 → 최근 턴(새것부터) → 질문과 비슷한 기억
    3. 빠진 턴       모델로 요약해 다음 질문부터 요약으로 넣는다(compress). 원문은 DB에 그대로 있다
    4. 실행 중       도구 결과가 쌓여 한도를 넘으면 오래된 결과부터 짧게 줄인다(shrink_tool_results)

토큰 수는 글자 수로 어림하고, 모델이 돌려준 실제 토큰 수로 비율을 고쳐 간다(TokenCounter).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from chat_ui.agent import toolcall
from common import config

MARGIN = 256              # 어림값이 틀릴 때를 위한 여유. 창의 10분의 1이 더 크면 그만큼 둔다
                          # (steps/p5_context.py에서 어림값이 실제보다 7% 적은 경우가 있었다)
KEEP_TURNS = 2            # 요약하지 않고 원문으로 남길 최근 턴
SUMMARY_TRIGGER = 6       # 요약하지 않은 턴이 이보다 많아지면 요약한다
SHRUNK = 200              # 줄인 도구 결과에 남길 글자 수
MEMORY_HEAD = "[내가 전에 알려 준 내용]\n"
MEMORY_TAIL = ("\n내가 직접 알려 준 것이라 문서에 없어도 맞는 내용이다. 질문의 답이 위에 있으면 도구를 쓰지 말고 그대로 답한다. "
               # 이 문장이 없으면 "출장 결재 전에 먼저 할 일이 있어?"에 기억을 두고도 "없다"고 답했다
               "먼저 할 일이나 순서를 묻는 질문이면 위에 적힌 일을 먼저 할 일로 알려 준다. "
               "답이 없으면 위 내용은 없는 것으로 본다.\n\n[질문]\n")
REF = re.compile(r"\b(?:event|mail|approval):\d+\b|\b[A-Z]{2,}-[A-Z0-9]+#[fsm]\d+\b")


class TokenCounter:
    """글자 수 × 비율. 실제 토큰 수를 받으면 비율을 고친다. 모자라게 세는 쪽이 위험해서 최근 값 중 큰 비율을 쓴다."""

    def __init__(self, ratio: float = 0.6, keep: int = 8):
        self.default, self.keep, self.seen = ratio, keep, []

    @property
    def ratio(self) -> float:
        return max(self.seen) if self.seen else self.default

    def __call__(self, text: str) -> int:
        return int(len(text) * self.ratio) + 1

    def learn(self, prompt: str, tokens: int | None) -> None:
        # 짧은 글은 비율이 들쭉날쭉하고, 캐시된 부분을 뺀 수가 오면 비율이 지나치게 작다
        if tokens and len(prompt) >= 500 and 0.2 <= tokens / len(prompt) <= 1.5:
            self.seen = (self.seen + [tokens / len(prompt)])[-self.keep:]


@dataclass
class Budget:
    window: int = config.LLM_NUM_CTX
    output: int = config.LLM_NUM_PREDICT        # 답이 들어갈 자리
    tool_results: int = 4096                    # 이번 실행에서 도구 결과가 들어갈 자리

    @property
    def prompt_limit(self) -> int:
        """실행 중 프롬프트가 넘으면 안 되는 크기."""
        return self.window - self.output - max(MARGIN, self.window // 10)

    @property
    def start_limit(self) -> int:
        """첫 프롬프트의 크기. 도구 결과가 들어갈 자리를 비워 둔다."""
        return self.prompt_limit - self.tool_results


@dataclass
class Context:
    """고른 결과. extra(앞 대화 요약)는 시스템 프롬프트 뒤에, history는 대화 턴으로, 기억은 질문 앞에 들어간다(ask)."""
    extra: str = ""
    history: list[dict] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)       # 자리가 없어 빠진 턴
    memories: list = field(default_factory=list)            # 실제로 넣은 기억
    report: list[dict] = field(default_factory=list)        # 무엇이 몇 토큰으로 들어갔는지

    @property
    def tokens(self) -> int:
        return sum(r["tokens"] for r in self.report if r["used"])

    def ask(self, question: str) -> str:
        """기억을 붙인 질문. 시스템 프롬프트 뒤에 두었을 때는 넘긴 기억과 다른 답이 많아서 질문 바로 앞에 둔다."""
        if not self.memories:
            return question
        return MEMORY_HEAD + "\n".join(f"- {m.content}" for m in self.memories) + MEMORY_TAIL + question


def turn_text(t: dict) -> str:
    return f"{t['user']}\n{t.get('assistant') or ''}\n" + "; ".join(t.get("actions") or [])


def build(question: str, *, base: str, tools_text: str = "", summary: str = "", history: list[dict] | None = None,
          memories: list | None = None, budget: Budget | None = None, count: Callable[[str], int] | None = None) -> Context:
    """base: 시스템 프롬프트와 규칙, tools_text: 도구 정의를 글자로 바꾼 것. 우선순위대로 남은 자리에 넣는다."""
    budget, count = budget or Budget(), count or TokenCounter()
    ctx = Context()

    def put(name: str, text: str, required: bool = False) -> bool:
        n = count(text)
        ok = required or ctx.tokens + n <= budget.start_limit
        ctx.report.append({"name": name, "tokens": n, "used": ok})
        return ok

    put("규칙", base, True)
    put("도구 정의", tools_text, True)
    put("질문", question, True)
    summary_block = f"\n\n[앞 대화 요약]\n{summary}" if summary else ""
    use_summary = bool(summary) and put("앞 대화 요약", summary_block)
    turns = list(history or [])
    while turns:                                    # 새것부터 넣다가 자리가 없으면 그보다 오래된 턴은 모두 뺀다
        if not put(f"턴 {len(turns)}", turn_text(turns[-1])):
            break
        ctx.history.insert(0, turns.pop())
    ctx.dropped = turns
    if memories and put("기억 안내", MEMORY_HEAD + MEMORY_TAIL):
        ctx.memories = [m for m in memories if put(f"기억 {m.id}", m.line())]
    ctx.extra = summary_block if use_summary else ""
    return ctx


# ---------------------------------------------------------------- 앞 대화 줄이기

SUMMARY_SYSTEM = """앞 대화를 다음 질문에 답할 때 쓸 수 있게 줄인다.
- 사용자가 부탁한 것, 정해진 것, 끝난 일과 남은 일을 남긴다. 인사와 설명은 뺀다.
- 날짜, 숫자, 사람 이름, 문서 번호와 [mail:12] 같은 번호는 그대로 쓴다.
- 한 일은 대화에 나온 말 그대로 쓴다. "결재를 올렸다"를 "결재 완료"나 "승인"으로 바꾸지 않는다.
- 대화에 없는 내용을 쓰지 않는다. 다섯 문장을 넘기지 않는다."""


def refs(turns: list[dict]) -> list[str]:
    """도구를 실행한 기록에 나온 번호. 요약하다 빠지면 다음에 '그 일정'을 찾을 수 없다."""
    return list(dict.fromkeys(REF.findall(" ".join(a for t in turns for a in t.get("actions") or []))))


def compress(llm, old_summary: str, turns: list[dict], emit: Callable[[dict], None] = lambda e: None,
             max_refs: int = 20) -> str:
    """앞 요약과 새로 줄일 턴을 합쳐 요약 하나로 만든다. 번호는 모델에게 맡기지 않고 코드가 덧붙인다."""
    body, _, old_refs = old_summary.partition("\n번호: ")
    talk = "\n\n".join(f"사용자: {t['user']}\n비서: {t.get('assistant') or ''}" for t in turns)
    prompt = toolcall.render([{"role": "system", "content": SUMMARY_SYSTEM},
                              {"role": "user", "content": (f"[지금까지의 요약]\n{body}\n\n" if body else "") + f"[새 대화]\n{talk}"}], [])
    out = llm.generate(prompt)
    emit({"type": "llm_raw", "node": "compress", "n": 0, "prompt": prompt, "prompt_delta": None, "output": out.text,
          "prompt_tokens": out.prompt_tokens, "output_tokens": out.output_tokens, "ms": out.ms,
          "done_reason": out.done_reason, "first_token": out.first_token, "request": out.request})
    text = out.text.strip()
    if not text:
        return old_summary
    keep = list(dict.fromkeys([r for r in old_refs.split(", ") if r] + refs(turns)))[-max_refs:]
    return text + (f"\n번호: {', '.join(keep)}" if keep else "")


def to_compress(turns: list[dict], dropped: list[dict]) -> list[dict]:
    """이번에 줄일 턴. 자리가 없어 빠졌거나, 요약하지 않은 턴이 너무 많아졌을 때 최근 턴만 남기고 줄인다."""
    n = max(len(dropped), len(turns) - KEEP_TURNS if len(turns) > SUMMARY_TRIGGER else 0)
    return turns[:n]


# ---------------------------------------------------------------- 실행 중에 쌓이는 도구 결과

def shrink_tool_results(limit: int, count: Callable[[str], int], emit: Callable[[dict], None] = lambda e: None):
    """run_loop의 fit에 넘길 함수. 한도를 넘으면 오래된 도구 결과부터 앞부분만 남긴다. 마지막 결과는 그대로 둔다."""

    def fit(messages: list[dict], tools: list[toolcall.Tool]) -> None:
        before = size = count(toolcall.render(messages, tools))
        if size <= limit:
            return
        n = 0
        for m in [m for m in messages if m.get("role") == "tool"][:-1]:
            if size <= limit:
                break
            if len(m["content"]) > SHRUNK + 60:
                m["content"] = m["content"][:SHRUNK] + " …(앞에서 읽은 결과라 줄였다. 다시 필요하면 도구를 부른다)"
                n += 1
                size = count(toolcall.render(messages, tools))
        emit({"type": "state", "node": "context", "state": {"줄인 도구 결과": n, "토큰(어림)": f"{before} → {size}", "한도": limit}})

    return fit
