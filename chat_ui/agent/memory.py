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
MIN_SCORE = 0.6           # 이보다 덜 비슷한 기억은 넘기지 않는다 (bge-m3 코사인 유사도, steps/p5_memory.py로 확인)
SAME_SCORE = 0.65         # 고치거나 지울 기억은 이보다 비슷해야 한다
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
        out = [Memory(**r) for r in rows if r["score"] >= min_score]
        if touch and out:
            with self.db.tx() as c:
                c.execute("UPDATE memories SET used_count=used_count+1, last_used_at=localtimestamp WHERE id=ANY(%s)",
                          ([m.id for m in out],))
        return out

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
- op: add(새 기억), update(아래 기억의 내용이 바뀜. content에 바뀐 뒤의 내용을 쓴다), delete(사용자가 잊어 달라고 함. content에 지울 기억을 그대로 쓴다)
- 기억할 것이 없으면 ops를 빈 목록으로 둔다. 이미 같은 내용의 기억이 있으면 넣지 않는다.
[예]
"앞으로 메일 끝에는 내 직함도 넣어 줘" → add, procedural, "메일 끝에는 사용자의 직함을 넣는다."
"어제 모니터링 회의에서 알림 기준을 바꾸기로 했어" → add, episodic, "(어제 날짜)에 모니터링 회의에서 알림 기준을 바꾸기로 했다."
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
    prompt = toolcall.render([{"role": "system", "content": EXTRACT_SYSTEM.format(today=date.today().isoformat(), existing=known)},
                              {"role": "user", "content": question}], [])
    out = llm.generate(prompt, format=OPS_SCHEMA)
    emit({"type": "llm_raw", "node": "memory", "n": 0, "prompt": prompt, "prompt_delta": None, "output": out.text,
          "prompt_tokens": out.prompt_tokens, "output_tokens": out.output_tokens, "ms": out.ms,
          "done_reason": out.done_reason, "first_token": out.first_token, "request": out.request})
    try:
        ops = json.loads(out.text).get("ops")
    except (json.JSONDecodeError, AttributeError):
        return []
    return [o for o in ops if isinstance(o, dict)] if isinstance(ops, list) else []


def _norm(s: str) -> str:
    return re.sub(r"[\s.,!?~]+", "", s)


def fix_year(content: str, question: str, kind: str, today: date | None = None) -> str:
    """사용자가 연도를 말하지 않았는데 모델이 다른 연도를 붙이면 올해로 고친다. 있었던 일이 미래가 되면 작년으로 본다."""
    today = today or date.today()
    if re.search(r"20\d\d|작년|지난해|내년|재작년|년 전|년 뒤", question):
        return content

    def fix(m: re.Match) -> str:
        try:
            d = date(today.year, int(m[3]), int(m[5]))
        except ValueError:
            return m[0]
        year = today.year - 1 if kind == "episodic" and d > today else today.year
        return f"{year}{m[2]}{m[3]}{m[4]}{m[5]}"

    return re.sub(r"(20\d\d)(\s*[-./년]\s*)(\d{1,2})(\s*[-./월]\s*)(\d{1,2})", fix, content)


def apply_ops(store: MemoryStore, user: str, question: str, ops: list[dict], source_turn: int | None = None,
              limit: int = 3) -> dict:
    """모델이 고른 것을 확인하고 저장한다. 저장한 것과 거른 이유를 함께 돌려준다.

    어느 기억을 고치거나 지울지는 모델에게 번호로 고르게 하지 않고 내용의 유사도로 찾는다.
    번호를 쓰게 했더니 KANANA가 관계없는 기억의 번호를 적어, 결재 방법이 로그 신청 날짜로 바뀐 적이 있다."""
    done, rejected = [], []
    for o in ops:
        op, kind = o.get("op"), o.get("kind")
        content = re.sub(r"\s+", " ", str(o.get("content") or "")).strip()
        why, near = "", None
        if SECRET.search(content):                       # 거른 기록에도 값이 남지 않게 맨 먼저 가린다
            why, content = "비밀 값으로 보임", "(가림)"
        elif len(done) >= limit:
            why = f"한 번에 {limit}개까지만 저장"
        elif op not in ("add", "update", "delete") or kind not in KINDS:
            why = "모르는 op 또는 kind"
        elif not 4 <= len(content) <= MAX_CONTENT:
            why = "길이가 맞지 않음"
        else:
            content = fix_year(content, question, kind)
            near = next(iter(store.search(user, content, k=1, min_score=SAME_SCORE, touch=False)), None)
            if op == "delete" and near is None:
                why = "지울 기억을 찾지 못함"
            elif op != "delete" and near and _norm(content) == _norm(near.content):
                why = "이미 있는 기억"
        if why:
            rejected.append({"op": op, "content": content, "why": why})
            continue
        if op == "delete":
            store.forget(user, near.id)
            done.append({"op": op, "id": near.id, "content": near.content})
            continue
        # 있었던 일은 사실이나 방법을 대신하지 않는다. 고칠 기억이 없으면 새 기억으로 넣는다
        old = near if op == "update" and near and (near.kind == "episodic") == (kind == "episodic") else None
        new = store.add(user, kind, content, source_turn=source_turn, replaces=old.id if old else None)
        done.append({"op": "update" if old else "add", "id": new, "kind": kind, "content": content,
                     **({"before": old.content} if old else {})})
    return {"done": done, "rejected": rejected}


def remember(store: MemoryStore, llm, user: str, question: str, *, source_turn: int | None = None,
             emit: Callable[[dict], None] = lambda e: None) -> dict:
    """답을 보낸 뒤에 부른다. 사용자의 말에서 기억할 것을 골라 저장한다. 비밀 값이 든 말은 모델에게 묻지도 않는다."""
    if SECRET.search(question):
        r = {"done": [], "rejected": [{"op": "add", "content": "(가림)", "why": "비밀 값으로 보임"}]}
    else:
        existing = store.search(user, question, k=8, min_score=0.3, touch=False)
        r = apply_ops(store, user, question, extract_ops(llm, question, existing, emit), source_turn)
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
