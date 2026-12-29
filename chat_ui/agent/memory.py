"""Agent Memory (5편). 대화를 저장하고, 대화가 끝나도 필요한 내용을 따로 기억한다.

- 짧은 기억: 대화의 턴(질문·답·실행한 도구). turns 표에 있어 서버를 껐다 켜도 이어진다.
- 긴 기억: 사용자가 말한 것 중 다음 대화에서도 쓸 내용. memories 표에 한 문장씩 둔다.
    semantic    사실·선호          "주간 보고는 금요일 오전에 쓴다"
    episodic    있었던 일          "10월 24일에 로그 보관 예외를 다시 신청했다"
    procedural  일하는 방법        "결재를 올리기 전에 팀장에게 메일로 먼저 알린다"
- State(지금 실행의 진행 상태: 계획 단계, 도구 결과)는 여기에 넣지 않는다. 실행이 끝나면 필요 없는 값이다.

무엇을 기억할지는 모델이 고르고, 저장해도 되는지는 코드가 확인한다(apply_ops).
비서의 답은 기억의 재료로 쓰지 않는다. 답이 틀렸을 때 틀린 내용이 사실처럼 남아 다음 답에도 들어가기 때문이다.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable

from psycopg.types.json import Jsonb

from chat_ui.agent import runlog, toolcall
from infra.groupware import db

log = logging.getLogger(__name__)

KINDS = {"semantic": "사실·선호", "episodic": "있었던 일", "procedural": "일하는 방법"}
WORD_SCORE = 0.45         # 질문과 같은 낱말이 있는 기억은 여기까지 넘긴다 ("회식 장소가 어떻게 됐지?"는 0.52였다)
MIN_SCORE = 0.6           # 이보다 덜 비슷한 기억은 넘기지 않는다 (bge-m3 코사인 유사도, steps/p5_memory.py로 확인)
SAME_SCORE = 0.65         # 지울 기억은 이보다 비슷해야 한다
FORGET_SCORE = 0.6        # 대상이 거의 다 같을 때는 여기까지 낮춘다 ("주간 보고 쓰는 날은 이제 잊어 줘"는 0.643이었다)
CHANGE_SCORE = 0.5        # 고칠 기억은 같은 대상인지 낱말로도 보므로(same_topic) 조금 낮게 둔다
MAX_CONTENT = 200         # 기억 한 줄의 길이 상한
EPISODIC_DAYS = 180       # 있었던 일은 이 기간이 지나면 찾지 않는다

# 비밀 값은 모델이 고르더라도 저장하지 않는다
SECRET = re.compile(r"비밀번호|패스워드|password|api[ _-]?key|secret|토큰은|주민등록|카드번호|계좌번호"
                    r"|\b\d{6}-[1-4]\d{6}\b|\b(?:\d{4}[- ]){3}\d{4}\b", re.IGNORECASE)


@dataclass
class Memory:
    id: int
    kind: str
    content: str
    created_at: str = ""
    score: float | None = None

    def line(self) -> str:
        return f"- ({self.created_at[:10]}, {KINDS[self.kind]}) {self.content}"


class MemoryStore:
    """기억 저장소. embedder는 글 목록을 1024차원 벡터 목록으로 바꾸는 함수(etl/embed.py)."""

    def __init__(self, embedder, dsn: str = runlog.DSN, schema: str = runlog.SCHEMA):
        db.migrate(dsn, schema, migrations=runlog.MIGRATIONS)
        self.db = db.Store(dsn, schema, max_size=4)
        self.embed = embedder
        self.model = getattr(embedder, "name", "embedder")

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------ 짧은 기억: 대화

    def add_turn(self, user: str, conversation: str, question: str, answer: str, actions: list[str] | None = None) -> int:
        with self.db.tx() as c:
            c.execute("INSERT INTO conversations(id,user_id) VALUES(%s,%s)"
                      " ON CONFLICT (user_id,id) DO UPDATE SET updated_at=localtimestamp", (conversation, user))
            return c.execute("INSERT INTO turns(user_id,conversation_id,question,answer,actions) VALUES(%s,%s,%s,%s,%s) RETURNING id",
                             (user, conversation, question, answer, Jsonb(actions or []))).fetchone()["id"]

    def turns(self, user: str, conversation: str, after: int = 0) -> list[dict]:
        """after 뒤의 턴을 오래된 것부터. assistant.messages_for의 history와 같은 모양이다."""
        rows = self.db.all("SELECT id,question,answer,actions FROM turns WHERE user_id=%s AND conversation_id=%s AND id>%s"
                           " ORDER BY id", (user, conversation, after))
        return [{"id": r["id"], "user": r["question"], "assistant": r["answer"], "actions": r["actions"]} for r in rows]

    def summary(self, user: str, conversation: str) -> tuple[str, int]:
        r = self.db.one("SELECT summary,summarized_upto FROM conversations WHERE user_id=%s AND id=%s", (user, conversation))
        return (r["summary"], r["summarized_upto"]) if r else ("", 0)

    def save_summary(self, user: str, conversation: str, summary: str, upto: int) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE conversations SET summary=%s, summarized_upto=%s, updated_at=localtimestamp"
                      " WHERE user_id=%s AND id=%s", (summary, upto, user, conversation))

    def delete_conversation(self, user: str, conversation: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM conversations WHERE user_id=%s AND id=%s", (user, conversation)).rowcount > 0

    # ------------------------------------------------------------ 긴 기억

    def _vector(self, text: str) -> str:
        return "[" + ",".join(f"{x:.7f}" for x in self.embed([text])[0]) + "]"

    def add(self, user: str, kind: str, content: str, *, source_turn: int | None = None,
            expires_at: datetime | None = None, replaces: int | None = None) -> int:
        """기억 하나를 저장한다. replaces를 주면 그 기억을 superseded로 바꾼다(같은 사용자의 것만)."""
        if expires_at is None and kind == "episodic":
            expires_at = datetime.now() + timedelta(days=EPISODIC_DAYS)
        vec = self._vector(content)
        with self.db.tx() as c:
            if replaces is not None and not c.execute("SELECT 1 FROM memories WHERE id=%s AND user_id=%s AND status='active' FOR UPDATE",
                                                      (replaces, user)).fetchone():
                raise KeyError(f"고칠 기억이 없습니다: {replaces}")
            new = c.execute("INSERT INTO memories(user_id,kind,content,source_turn,embedding,embed_model,expires_at)"
                            " VALUES(%s,%s,%s,%s,%s::public.vector,%s,%s) RETURNING id",
                            (user, kind, content, source_turn, vec, self.model, expires_at)).fetchone()["id"]
            if replaces is not None:
                c.execute("UPDATE memories SET status='superseded', superseded_by=%s WHERE id=%s", (new, replaces))
        return new

    def search(self, user: str, query: str, k: int = 5, min_score: float = MIN_SCORE, touch: bool = True) -> list[Memory]:
        """질문과 비슷한 기억. 다른 사용자, 바뀌기 전 내용, 기한이 지난 것은 찾지 않는다."""
        vec = self._vector(query)
        rows = self.db.all(
            "SELECT id,kind,content,created_at, 1-(embedding OPERATOR(public.<=>) %s::public.vector) AS score FROM memories"
            " WHERE user_id=%s AND status='active' AND embed_model=%s AND (expires_at IS NULL OR expires_at>localtimestamp)"
            " ORDER BY embedding OPERATOR(public.<=>) %s::public.vector LIMIT %s", (vec, user, self.model, vec, k))
        words = set(stems(query))
        out = [Memory(**r) for r in rows if r["score"] >= min_score
               or min_score == MIN_SCORE and r["score"] >= WORD_SCORE
               and 2 * len(words & set(topic(r["content"]))) >= max(1, len(topic(r["content"])))]
        if touch and out:
            self.touch([m.id for m in out])
        return out

    def touch(self, ids: list[int]) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE memories SET used_count=used_count+1, last_used_at=localtimestamp WHERE id=ANY(%s)", (ids,))

    def list(self, user: str, include_old: bool = False) -> list[dict]:
        return self.db.all("SELECT id,kind,content,status,superseded_by,source_turn,expires_at,used_count,last_used_at,created_at"
                           " FROM memories WHERE user_id=%s" + ("" if include_old else " AND status='active'")
                           + " ORDER BY id DESC", (user,))

    def forget(self, user: str, memory_id: int) -> bool:
        """사용자가 지워 달라고 한 기억. 바뀌기 전 내용까지 실제로 지운다."""
        with self.db.tx() as c:
            rows = c.execute("WITH RECURSIVE old(id) AS (SELECT id FROM memories WHERE id=%s AND user_id=%s"
                             " UNION SELECT m.id FROM memories m JOIN old ON m.superseded_by=old.id)"
                             " DELETE FROM memories WHERE id IN (SELECT id FROM old) RETURNING id", (memory_id, user)).fetchall()
        return bool(rows)

    def purge_expired(self) -> int:
        with self.db.tx() as c:
            return c.execute("DELETE FROM memories WHERE expires_at<=localtimestamp").rowcount


# ---------------------------------------------------------------- 무엇을 기억할지 고르기

EXTRACT_SYSTEM = """너는 업무 비서의 기억 담당이다. 오늘은 {today}이다.
사용자의 말에서 다음 대화에서도 쓸 내용만 골라 기억을 고친다.
- 기억할 것: 사용자의 선호, 맡은 일, 일하는 방법, 사용자가 직접 알려 준 사실과 있었던 일
- 기억하지 않을 것: 질문이나 부탁 자체, 인사, 이번 한 번만 필요한 내용, 비밀번호 같은 비밀 값
- content는 주어가 있는 한 문장으로 쓴다. 사용자의 말에 없는 내용을 보태지 않는다. "내일" 같은 말은 날짜로 바꾼다.
- kind: semantic(사실·선호), episodic(있었던 일), procedural(일하는 방법)
- op: add(새 기억), update(아래 기억의 내용이 바뀜. content에 바뀐 뒤의 내용을 쓰고, 바뀌지 않은 내용도 함께 적는다), delete(사용자가 잊어 달라고 함. content에 지울 기억을 그대로 쓴다)
- 기억할 것이 없으면 ops를 빈 목록으로 둔다. 이미 같은 내용의 기억이 있으면 넣지 않는다.
[예]
"앞으로 메일 끝에는 내 직함도 넣어 줘" → add, procedural, "메일 끝에는 사용자의 직함을 넣는다."
"어제 모니터링 회의에서 알림 기준을 바꾸기로 했어" → add, episodic, "{yesterday}에 모니터링 회의에서 알림 기준을 바꾸기로 했다."
"다음 주 회의가 몇 시야?" → 빈 목록
[지금 있는 기억]
{existing}
JSON만 쓴다."""

OPS_SCHEMA = {"type": "object", "required": ["ops"], "properties": {"ops": {"type": "array", "items": {
    "type": "object", "required": ["op", "kind", "content"], "properties": {
        "op": {"type": "string", "enum": ["add", "update", "delete"]},
        "kind": {"type": "string", "enum": list(KINDS)}, "content": {"type": "string"}}}}}}


def extract_ops(llm, question: str, existing: list[Memory], emit: Callable[[dict], None] = lambda e: None) -> list[dict]:
    """모델에게 사용자의 말과 비슷한 기존 기억만 보여 주고, 기억을 어떻게 고칠지 JSON으로 쓰게 한다."""
    known = "\n".join(f"- ({m.kind}) {m.content}" for m in existing) or "(없음)"
    prompt = toolcall.render([{"role": "system", "content": EXTRACT_SYSTEM.format(
                                  today=date.today().isoformat(), yesterday=(date.today() - timedelta(days=1)).isoformat(), existing=known)},
                              {"role": "user", "content": question}], [])
    out = llm.generate(prompt, format=OPS_SCHEMA)
    emit({"type": "llm_raw", "node": "memory", "n": 0, "prompt": prompt, "prompt_delta": None, "output": out.text,
          "prompt_tokens": out.prompt_tokens, "output_tokens": out.output_tokens, "ms": out.ms,
          "done_reason": out.done_reason, "first_token": out.first_token, "request": out.request})
    try:
        ops = json.loads(out.text).get("ops")
    except (json.JSONDecodeError, AttributeError):
        emit({"type": "state", "node": "memory", "state": {"경고": "모델이 쓴 JSON을 읽지 못해 이번 말은 기억하지 않았습니다"}})
        return []
    return [o for o in ops if isinstance(o, dict)] if isinstance(ops, list) else []


# 질문과 한 번짜리 부탁은 모델에게 보내지 않는다. 실제 실행에서 "회식 장소가 어떻게 됐지?"라고 묻기만 했는데
# KANANA가 delete를 내서 기억이 지워졌고, "주간 보고는 언제 쓰면 돼?"에는 말하지 않은 시각을 붙여 update를 냈다.
STANDING = re.compile(r"앞으로|이제부터|다음부터|항상|언제나|매번|(?:^|\s)늘\s|기억해")
FORGET = re.compile(r"잊어\s*(줘|주|달|라|버려|도)|기억[^.!?]{0,12}(지워|삭제|빼)|기억하지\s*(마|말)")
# "며칠 전에", "얼마 안 남아서", "뭐든", "누가 할지 정했어"처럼 묻는 뜻이 아닌 말. 의문사를 찾기 전에 지운다
NOT_ASKING = re.compile(r"(며칠|얼마|몇\s*\S{1,3})\s*(전|뒤|후|안|씩|만에)(에|부터|\s|$)|(언제|어디|누구|무엇|뭐)(나|든|라도|서든|서나)"
                        r"|(무슨|어떤|어느|누가|뭘|몇)[^.?!]{0,15}(든|든지|라도|해도|와도|어도|아도)(\s|$)"
                        r"|(언제|어디|누구|누가|뭐|뭘|무엇|무슨|며칠|몇|얼마|어떻게|어떤|어느)[^.?!]{0,15}지(는|를|도)?\s[^.?!]*[았었했됐렸졌갔왔냈]\S{0,3}[.!~\s]*$")
WH = re.compile(r"언제|어디|누구|누가|뭐|뭘|무엇|무슨|며칠|몇|얼마|어떻게|어떤|어느")
ASK_END = re.compile(r"((?<!니)까|[았었했됐있없하되]나|나요|는가|은가|인가|냐|궁금해|알고 싶어)요?[.!~\s]*$")
REQUEST = re.compile(r"((줘|줘요|줘\s*봐|주세요|줄래|주라|다오|부탁해|부탁드려|부탁드립니다|줄 수 있어)요?|(확인|검색|요약|정리|조회|부탁)(\s*좀)?|\s좀)[.!~\s]*$")


# "이제"만 있는 말은 바꾸라는 뜻이 아닐 때가 많다("이제 워크샵 준비는 끝났어"). 누가 맡거나 무엇으로 한다는 말이 뒤에 있을 때만 본다
CHANGED = re.compile(r"바뀌|바뀐|바꿨|바꾸기로|변경|대신|말고|아니라|옮기기로|옮겼|옮겨졌|넘어갔|넘기기로|다시 (잡|정)|새로 (잡|정)|미뤄|미루기로|밀렸|당겨"
                     r"|이제\s[^.?!]*(맡|담당|기로 (했|정)|(으로|로) (해|한|하|써|쓰))")
# "줘"가 없는 부탁. "나는 금요일 오전에 써"처럼 무엇이 어떻다고 말하는 문장과 구분하려고 은/는/내가가 없을 때만 부탁으로 본다
BARE_REQUEST = re.compile(r"(보내|써|적어|올려|만들어|잡아|옮겨|지워|알려|바꿔|고쳐|넣어|빼|찾아|보여|시켜|미뤄|당겨|돌려|불러|읽어"
                          r"|(초대|삭제|취소|승인|반려|통과|추가|등록|예약|전달|회신|답장|작성|변경|공유|수정|정리|요약|번역|확인|조회|검색|상신)(해|시켜))[.!~\s]*$"
                          r"|[가-힣]자[.!~\s]*$")
SUBJECT = re.compile(r"[가-힣A-Za-z0-9][은는]\s|내가 |제가 |우리가 ")
STATEMENT_END = re.compile(r"([았었했됐렸졌갔왔냈꿨뀌혔]\S{0,3}|이야|야|예요|이에요|이다|입니다|합니다|거든|대|있어|있어요|좋아|좋아해|싫어|셔|셔요|세요|맡아|[으]?면 돼|야 돼)[.!~\s]*$"
                           r"|^(나는|저는|내가|제가)\s")
WRITE_WORDS = re.compile(r"보내|올려|올리|만들|잡아|잡자|추가|등록|승인|반려|작성|예약|취소|답장|전달|상신|회신")


def _asks(s: str) -> bool:
    if s.endswith("?") or ASK_END.search(s):
        return True
    return not s.rstrip(".!~ ").endswith("다") and bool(WH.search(NOT_ASKING.sub(" ", s)))


def told(text: str) -> str:
    """사용자의 말에서 알려 준 문장만 남긴다. 질문은 빼고, 부탁은 "앞으로"처럼 계속 지킬 일이거나 잊어 달라는 말일 때만 남긴다.
    문장 모양만 보므로 질문이 섞여 들어올 수 있다. 그래서 저장된 기억을 바꾸기 전에 apply_ops가 다시 확인한다."""
    out = []
    for s in (x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", text.strip())):
        if not s or s.endswith("?"):
            continue
        if FORGET.search(s) or STANDING.search(s) or not (
                _asks(s) or REQUEST.search(s) or BARE_REQUEST.search(s) and not SUBJECT.search(s)):
            out.append(s)
    return " ".join(out)


def only_told(text: str) -> bool:
    """부탁 없이 알려 주기만 한 말인지. 이때는 쓰기 도구를 붙이지 않는다(runner).
    실제 실행에서 "주간 보고 쓰는 날이 바뀌었어"라는 말에 다른 사람의 결재를 반려하려고 한 적이 있다."""
    return bool(text.strip()) and told(text) == " ".join(text.split()) and bool(STATEMENT_END.search(text)) and not WRITE_WORDS.search(text)


DENIAL = re.compile(r"없습니다|없어요|없는 것으로|못했습니다|찾을 수 없|확인할 수 없|알 수 없|모릅니다|모르겠|안내된 바|어렵습니다|제공되지|있지 않|되지 않|확인해야|확인이 필요|다를 수 있|문의해|문의하")


def says_memory(answer: str, memories: list) -> bool:
    """답에 넘긴 기억의 내용이 들어 있는지. "회식 장소"처럼 대상을 가리키는 낱말은 질문에도 있으므로 빼고 본다."""
    said = set(stems(answer))
    return any(said & (set(stems(m.content)) - set(topic(m.content)) - GENERIC) for m in memories)


def looks_unanswered(question: str, answer: str) -> bool:
    """질문에 "없다, 모른다"고만 답했는지. 도구를 쓰지 않고 이렇게 답했으면 runner가 기억과 앞 대화를 빼고 한 번 더 묻는다."""
    return not told(question) and bool(DENIAL.search(answer))


# ---- 낱말로 확인하기. 한국어는 조사가 붙으므로 앞 두 글자만 견준다(회식은 = 회식, 목요일에 = 목요)

COMMON = {"사용", "사람", "언제", "어디", "누구", "누가", "무엇", "어떻", "어떤", "얼마", "며칠", "알려", "말한", "말했", "내용", "이번", "지난",
          "다음", "오늘", "먼저", "처음", "우리", "제가", "내가", "나는", "저는", "있다", "있어", "한다", "했다", "하는", "하기", "됐지", "것은",
          "이제", "앞으", "항상", "관련", "대한", "대해", "때는", "경우", "해야", "하고", "그리", "정도", "일이", "기록"}


def stems(text: str) -> list[str]:
    return list(dict.fromkeys(w[:2].lower() for w in re.findall(r"[0-9A-Za-z가-힣]{2,}", text) if w[:2] not in COMMON))


GENERIC = {"장소", "날짜", "시간", "담당", "일정", "예산", "요일", "방법", "인원", "분기", "올해", "내년", "작년", "요즘", "현재", "새로",
           "모이", "모여", "위치", "시각", "금액", "비용", "책임", "참석", "마감", "출발", "기한", "기간", "주기", "양식", "형식"}


def topic(content: str) -> list[str]:
    """무엇에 대한 기억인지. "GPU 서버 구매 건은 …"이면 GPU, 서버, 구매. 날짜와 "장소" 같은 흔한 말은 뺀다."""
    words, generic = [], []
    content = DATE.sub(" ", content)
    for w in re.findall(r"[0-9A-Za-z가-힣]+", content):
        for x in stems(w):
            if not x[0].isdigit() and x not in words:
                (generic if x in GENERIC else words).append(x)
        if words and re.search(r"([은는이가을를에와과]|에서)$", w) and len(w) > 1:
            break
    return words or generic


def same_topic(old: str, new: str, text: str) -> bool:
    """새 내용이 옛 기억과 같은 것에 대한 말이고, 달라진 부분이 사용자의 말에 있는지."""
    t, said, now = topic(old), stems(text), stems(new)
    changed = [w for w in now if w not in stems(old)]
    return (bool(t) and sum(w in said or w in now for w in t) >= 0.7 * len(t)
            and any(w in said for w in t) and sum(w in said for w in changed) * 2 >= max(1, len(changed)))


ONES = {"한": 1, "하나": 1, "두": 2, "둘": 2, "세": 3, "셋": 3, "네": 4, "넷": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9}
TENS = {"열": 10, "스물": 20, "스무": 20, "서른": 30, "마흔": 40, "쉰": 50}
NATIVE = re.compile(rf"(?:^|(?<=\s))({'|'.join(TENS)})?({'|'.join(sorted(ONES, key=len, reverse=True))})?(?=\s|시|명|개|대|번|줄|잔|장|건|살|달|$)")


SINO = {c: i for i, c in enumerate("일이삼사오육칠팔구", 1)}


def sino(word: str) -> int:
    """백오십만 → 1500000"""
    total = part = digit = 0
    for c in word:
        if c in SINO:
            digit = SINO[c]
        elif c in "십백천":
            part, digit = part + (digit or 1) * {"십": 10, "백": 100, "천": 1000}[c], 0
        else:
            total, part, digit = total + (part + digit or 1) * {"만": 10_000, "억": 100_000_000}[c], 0, 0
    return total + part + digit


def said_numbers(text: str) -> set[int]:
    text = text.replace(",", "")
    out = {int(n) for n in re.findall(r"\d+", text)}
    unit = {"천": 1000, "만": 10_000, "억": 100_000_000}
    out |= {int(n) * unit[u] for n, u in re.findall(r"(\d+)\s*([천만억])", text)}
    out |= {TENS.get(t, 0) + ONES.get(o, 0) for t, o in NATIVE.findall(text) if t or o}
    out |= {sino(w) for w in re.findall(r"[일이삼사오육칠팔구십백천만억]{2,}", text)}
    if re.search(r"시\s*반", text):
        out.add(30)
    if re.search(rf"(\d|{'|'.join([*TENS, *ONES])})\s*시(?!간)", text):                            # 오후 세 시 → 15시
        out |= {n + 12 for n in out if n <= 12}
    return out


RELATIVE_DAY = re.compile(r"오늘|어제|그제|그저께|내일|모레|글피|요일|지난|이번|다음|전에|뒤에|방금|아까")
DATE = re.compile(r"(20\d\d\s*[-./년]\s*)?\d{1,2}\s*[-./월]\s*\d{1,2}(\s*일)?")


def made_up_numbers(content: str, text: str, old: str = "") -> list[int]:
    """사용자의 말과 고칠 기억(old)에 없는 숫자. "어제"처럼 날짜로 바꿔 쓸 말이 있으면 날짜는 보지 않는다."""
    if RELATIVE_DAY.search(text):
        content = DATE.sub(" ", content)
    content = re.sub(r"20\d\d(?=\s*[-./년])", " ", content)                       # 연도는 fix_year가 본다
    said = said_numbers(text) | {int(n) for n in re.findall(r"\d+", old.replace(",", ""))}
    return [int(n) for n in re.findall(r"\d+", content.replace(",", "")) if int(n) not in said]


def tidy(content: str) -> str:
    """모델이 쓴 문장에서 빈칸과 짝이 맞지 않는 괄호를 고친다. 실제로 "목요일 오후)에 작성한다"가 저장된 적이 있다."""
    content = re.sub(r"\s+", " ", content).strip()
    content = re.sub(r"\(\s+", "(", re.sub(r"\s+\)", ")", content))
    if content.count("(") != content.count(")"):
        content = re.sub(r"[()]", "", content)
    return re.sub(r"^\((20\d\d-\d\d-\d\d)\)", r"\1", content)


def drop_today(content: str, text: str) -> str:
    """사용자가 날짜를 말하지 않았는데 모델이 붙인 오늘 날짜를 뺀다."""
    if RELATIVE_DAY.search(text) or DATE.search(text):
        return content
    t = date.today()
    return re.sub(rf"\(?{t.year}\s*[-./년]\s*0?{t.month}\s*[-./월]\s*0?{t.day}(?!\d)(\s*일)?\)?(부터|에|부로)?\s*", "", content).strip()


def note(question: str, done: list[dict], rejected: list[dict] | None = None) -> str:
    """기억을 바꾼 내용을 답 뒤에 코드가 적는다. 모델은 하지 않은 일도 "제외하겠습니다"라고 답한다."""
    names = {"add": "저장", "update": "수정", "delete": "지움"}
    lines = [f"- {names[d['op']]}: " + (f"{d['before']} → " if d.get("before") else "") + d["content"] for d in done]
    if not any(d["op"] == "delete" for d in done) and FORGET.search(question):
        lines.append("- 지울 기억을 찾지 못해 지우지 않았습니다. 설정(⚙)의 기억 목록에서 직접 지울 수 있습니다.")
    elif not done and (CHANGED.search(question) or STANDING.search(question)) and told(question) and not SECRET.search(question):
        whys = [r["why"] for r in rejected or []]
        if "이미 있는 기억" not in whys:                      # 모델은 저장하지 못했어도 "변경된 것으로 이해했습니다"라고 답한다
            lines.append(f"- 이번 말은 기억에 저장하지 못했습니다{' (' + whys[-1] + ')' if whys else ''}.")
    return "\n\n[기억 기록]\n" + "\n".join(lines) if lines else ""


def guard_secret(question: str, answer: str) -> str:
    """비밀 값은 기억하지 않는데 모델이 "기억해 두겠습니다"라고 답하므로, 실제로 한 일을 코드가 덧붙인다."""
    if not SECRET.search(question):
        return answer
    return answer + "\n\n⚠ 확인: 비밀 값으로 보이는 내용이 있어 기억에 저장하지 않았습니다. 대화 기록에는 원문이 남습니다."


def _norm(s: str) -> str:
    return re.sub(r"[\s.,!?~]+", "", s)


AHEAD = re.compile(r"출시|예정|마감|까지|기로 (했|정)|(으로|로) (정했|잡혔|잡았)|오픈")


def fix_year(content: str, question: str, today: date | None = None) -> str:
    """사용자가 연도를 말하지 않았는데 모델이 다른 연도를 붙이면 고친다. 지난 일은 가장 가까운 지난 날짜로, 나머지는 다가올 날짜로 본다."""
    today = today or date.today()
    if re.search(r"20\d\d|작년|지난해|내년|재작년|년 전|년 뒤", question):
        return content
    # "변경됐어"의 과거형은 날짜가 지났다는 뜻이 아니다
    past = not AHEAD.search(question) and re.search(r"[았었했됐갔왔]", re.sub(rf"({CHANGED.pattern})\S*", " ", question))

    def fix(m: re.Match) -> str:
        try:
            d = date(today.year, int(m[3]), int(m[5]))
        except ValueError:
            return m[0]
        if past:
            year = today.year - 1 if d > today else today.year
        else:                                                # "출장이 1월 21일로 변경됐어"를 12월에 말했으면 내년이다
            year = today.year + 1 if d < today else today.year
        return f"{year}{m[2]}{m[3]}{m[4]}{m[5]}"

    return re.sub(r"(20\d\d)(\s*[-./년]\s*)(\d{1,2})(\s*[-./월]\s*)(\d{1,2})", fix, content)


CHANGE_VERBS = {"바뀌", "바뀐", "바꿨", "변경", "옮기", "옮겼", "넘어", "다시", "새로", "맡게", "맡기", "대신", "말고", "정했", "잡았", "됐어"}
MERGE_SYSTEM = """기억 한 문장을 사용자의 새 말에 맞게 고친다.
- 바뀐 부분만 새 말대로 바꾸고, 바뀌지 않은 내용은 그대로 둔다.
- 바뀐 뒤의 내용만 쓴다. 예전 내용이나 "바뀌었다"는 말은 쓰지 않는다. 두 글에 없는 내용은 쓰지 않는다.
[예]
기억: 월간 회의는 3층에서 하고 참석자는 7명이다. / 새 말: 월간 회의 장소가 5층으로 바뀌었어
→ {"content": "월간 회의는 5층에서 하고 참석자는 7명이다."}
JSON만 쓴다."""
MERGE_SCHEMA = {"type": "object", "required": ["content"], "properties": {"content": {"type": "string"}}}


def subject(said: str) -> list[str]:
    """새 말이 무엇에 대한 것인지. "워크샵 버스 예약은 …"이면 워크, 버스, 예약."""
    # "주간 보고 쓰는 날이"의 주어는 "주간 보고"다. "쓰는 날", "가는 곳"은 흔한 말인 "장소"로 바꿔 놓고 찾는다
    said = re.sub(r"[가-힣]+[는은]\s+(날|곳|데|사람|때|시간|장소|요일|방법|방식|양식)(짜)?(이|가|은|는|을|를)?(?=\s|$)", "장소가", DATE.sub(" ", said))
    out = []
    for w in re.findall(r"[0-9A-Za-z가-힣]+", said):
        if re.search(r"(으로|로|에서)$", w) and len(w) > 2 or w[:2] in CHANGE_VERBS:
            break
        out += [x for x in stems(w) if not x[0].isdigit()]
        if out and len(w) > 1 and re.search(r"[은는이가을를]$", w):
            break
    return out


def other_subject(old: str, said: str) -> bool:
    """새 말의 주어에 옛 기억에 없는 것이 있는지. 워크샵 장소와 "워크샵 버스 예약"은 다른 이야기다."""
    known = stems(DATE.sub(" ", old))
    return any(w not in known and w not in GENERIC for w in subject(said))


def change(store: MemoryStore, llm, user: str, said: str, source_turn: int | None = None,
           emit: Callable[[dict], None] = lambda e: None) -> dict | None:
    """"바뀌었어"라는 말에 맞는 기억을 코드가 찾아 고친다. 없으면 None.

    무엇을 고칠지 모델에게 맡겼더니 옛 기억을 지우라고만 하거나, 새 기억을 따로 만들어 둘 다 남거나, 바뀌지 않은 내용(예산)을 빠뜨렸다.
    그래서 고칠 기억은 코드가 찾고, 모델은 두 문장을 합치기만 한다. 합친 문장에 없던 말이 섞이거나 있던 숫자가 빠지면 옛 기억을 고치지 않는다."""
    words = stems(said)
    if not said.strip():
        return None
    old = next((m for m in store.search(user, said, k=5, min_score=WORD_SCORE - 0.01, touch=False)
                if (t := topic(m.content)) and sum(w in words for w in t) >= 0.7 * len(t)), None)
    if old is None:
        return None
    undated = DATE.sub(" ", old.content)                     # 기억에 적힌 날짜의 숫자를 인원이나 금액으로 보지 않는다
    before = stems(undated)
    if other_subject(old.content, said):
        return None
    added = [w for w in words if w not in before and w not in CHANGE_VERBS]
    if not added:                                            # "회식 장소 변경됐어."처럼 무엇으로 바뀌었는지가 없다
        return None
    prompt = toolcall.render([{"role": "system", "content": MERGE_SYSTEM},
                              {"role": "user", "content": f"기억: {old.content} / 새 말: {said}"}], [])
    out = llm.generate(prompt, format=MERGE_SCHEMA)
    emit({"type": "llm_raw", "node": "memory", "n": 0, "prompt": prompt, "prompt_delta": None, "output": out.text,
          "prompt_tokens": out.prompt_tokens, "output_tokens": out.output_tokens, "ms": out.ms,
          "done_reason": out.done_reason, "first_token": out.first_token, "request": out.request})
    try:
        new = fix_year(drop_today(tidy(str(json.loads(out.text)["content"])), said), said)
    except (json.JSONDecodeError, KeyError, TypeError):
        new = ""
    now = stems(new)
    lost = set(re.findall(r"\d+(?!\d*\s*(?:층|호|관|동))", undated)) - set(re.findall(r"\d+", new))
    if (not 4 <= len(new) <= MAX_CONTENT or _norm(new) == _norm(old.content) or made_up_numbers(new, said, old.content)
            or sum(w not in before and w not in words for w in stems(DATE.sub(" ", new))) > 1 or not any(w in now for w in added)
            or lost and not re.search(r"\d", said)
            or any(w in said and w not in new for w in ("오전", "오후"))):   # "목요일 오후로"를 "목요일 오전"으로 합친 적이 있다
        return None
    new_id = store.add(user, old.kind, new, source_turn=source_turn, replaces=old.id)
    return {"op": "update", "id": new_id, "kind": old.kind, "content": new, "before": old.content}


def unmix(content: str, said: str, memories: list[dict]) -> str:
    """다른 기억의 내용이 섞였으면 사용자의 말을 그대로 쓴다. 버스 예약을 말했는데 GPU 담당자까지 한 문장으로 쓴 적이 있다."""
    extra = {w for w in stems(DATE.sub(" ", content)) if w not in stems(said)}
    others = [m["content"] for m in memories if not set(topic(m["content"])) & set(stems(said))]
    if any(len(extra & set(stems(m))) >= 2 for m in others) and _norm(content) not in {_norm(m) for m in others}:
        return tidy(said)[:MAX_CONTENT]
    return content


def to_forget(m: Memory, question: str) -> bool:
    """잊어 달라는 말이 이 기억을 가리키는지. 비슷한 정도가 조금 모자라면 대상이 같은지 낱말로 더 확인한다."""
    t, asked = set(topic(m.content)), set(stems(question))
    if not t & asked:
        return False
    if m.score >= SAME_SCORE:
        return True
    # "주간 보고 양식은 잊어 줘"로 주간 보고를 쓰는 날을 지우지 않는다
    return (m.score >= FORGET_SCORE and len(t & asked) >= 0.7 * len(t) and not other_subject(m.content, question)
            and not (asked & GENERIC) - set(stems(m.content)))


def apply_ops(store: MemoryStore, user: str, question: str, ops: list[dict], source_turn: int | None = None,
              limit: int = 3) -> dict:
    """모델이 고른 것을 확인하고 저장한다. 저장한 것과 거른 이유를 함께 돌려준다.

    어느 기억을 고치거나 지울지는 모델에게 번호로 고르게 하지 않고 내용의 유사도로 찾는다.
    번호를 쓰게 했더니 KANANA가 관계없는 기억의 번호를 적어, 결재 방법이 로그 신청 날짜로 바뀐 적이 있다."""
    done, rejected = [], []
    for o in ops:
        op, kind = o.get("op"), o.get("kind")
        content = tidy(str(o.get("content") or ""))
        why, near, old = "", None, None
        if SECRET.search(content):                       # 거른 기록에도 값이 남지 않게 맨 먼저 가린다
            why, content = "비밀 값으로 보임", "(가림)"
        elif len(done) >= limit:
            why = f"한 번에 {limit}개까지만 저장"
        elif op not in ("add", "update", "delete") or kind not in KINDS:
            why = "모르는 op 또는 kind"
        elif not 4 <= len(content) <= MAX_CONTENT:
            why = "길이가 맞지 않음"
        else:
            content = unmix(fix_year(drop_today(content, question), question), question, store.list(user))
            found = store.search(user, content, k=5, min_score=CHANGE_SCORE, touch=False)
            if op == "delete":                               # 지우려는 기억이 사용자가 말한 것인지
                near = next((m for m in found if to_forget(m, question)), None)
            else:
                near = next((m for m in found if _norm(m.content) == _norm(content)), None)
            old = next((m for m in found if (m.kind == "episodic") == (kind == "episodic")
                        and same_topic(m.content, content, question)
                        and not other_subject(m.content, question)), None) if op == "update" else None
            extra = made_up_numbers(content, question, old.content if old else "") if op != "delete" else []
            if extra:
                why = f"사용자가 말하지 않은 숫자: {', '.join(map(str, extra))}"
            elif op == "delete" and not FORGET.search(question):
                why = "잊어 달라는 말이 없음"
            elif op == "delete" and near is None:
                why = "지울 기억을 찾지 못함"
            elif op != "delete" and near:
                why = "이미 있는 기억"
        if why:
            rejected.append({"op": op, "content": content, "why": why})
            continue
        if op == "delete":
            store.forget(user, near.id)
            done.append({"op": op, "id": near.id, "content": near.content})
            continue
        # 있었던 일은 바뀌었다는 말이 없으면 사실이나 방법을 대신하지 않는다. 고칠 기억이 없으면 새 기억으로 넣는다
        new = store.add(user, kind, content, source_turn=source_turn, replaces=old.id if old else None)
        done.append({"op": "update" if old else "add", "id": new, "kind": kind, "content": content,
                     **({"before": old.content} if old else {})})
    return {"done": done, "rejected": rejected}


def remember(store: MemoryStore, llm, user: str, question: str, *, source_turn: int | None = None,
             wrote: bool = False, emit: Callable[[dict], None] = lambda e: None) -> dict:
    """답을 보낸 뒤에 부른다. 사용자의 말에서 기억할 것을 골라 저장한다. 비밀 값이 든 말과 질문은 모델에게 묻지도 않는다.
    wrote: 이번에 쓰기 도구를 부르려고 했는지. 그때는 있었던 일을 저장하지 않는다. 승인하지 않은 메일을 "보냈다"고 기억한 적이 있다."""
    store.purge_expired()
    text = told(question)
    if SECRET.search(question):
        r = {"done": [], "rejected": [{"op": "add", "content": "(가림)", "why": "비밀 값으로 보임"}]}
    elif not text:
        r = {"done": [], "rejected": []}
    else:
        done, rest = [], []
        parts = re.split(r"(?<=[.!?])\s+", text)
        while parts:
            s, d = parts.pop(0), None
            if CHANGED.search(s) and not FORGET.search(s):
                d = change(store, llm, user, s, source_turn, emit)
                if d is None and parts:                      # "회식 장소 변경됐어. 강남 미소식당이야"는 두 문장을 같이 본다
                    d = change(store, llm, user, f"{s} {parts[0]}", source_turn, emit)
                    if d:
                        parts.pop(0)
            done.append(d) if d else rest.append(s)
        r = {"done": [], "rejected": []}
        if rest:
            text = " ".join(rest)
            existing = store.search(user, text, k=8, min_score=0.3, touch=False)
            ops = extract_ops(llm, text, existing, emit)
            r = apply_ops(store, user, text, [o for o in ops if not (wrote and o.get("kind") == "episodic")], source_turn)
        r["done"] = done + r["done"]
    emit({"type": "state", "node": "memory", "state": {"저장": r["done"], "거름": r["rejected"]}})
    return r


# ---------------------------------------------------------------- 서버가 같이 쓰는 저장소

_default: MemoryStore | None = None
_lock = threading.Lock()


def default() -> MemoryStore:
    global _default
    with _lock:
        if _default is None:
            from etl import embed
            _default = MemoryStore(embed.get("ollama"))
        return _default


def set_default(s: MemoryStore | None) -> None:
    """테스트에서 임시 스키마와 가짜 임베더로 바꿀 때 쓴다."""
    global _default
    _default = s
