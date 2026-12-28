r"""5편 (4) 실습: 한 주제의 원본을 모아 KANANA에게 위키 페이지 한 장을 쓰게 하고, 그 페이지만 주고 다시 묻는다.

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_wiki.py                 # 페이지를 쓰고, 그 페이지로 묻기 3번
    .\.venv\Scripts\python.exe steps\p5_wiki.py --page <파일>   # 이미 쓴 페이지로 묻기만

원본은 docs 스키마의 조각과 그래프에 있는 그룹웨어 결재다. DB는 읽기만 한다.
결과: blog/logs/p5_wiki_<시각>.md (페이지), .json (원본, 지시문, 답)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TOPIC = "로컬 LLM 게이트웨이 요청 로그의 보관 기간"
QUESTION = "요청 로그는 지금 며칠 동안 보관하고 있어?"
CHUNKS = ["POL-SEC:structure:008", "POL-SEC:structure:009", "POL-SEC:structure:010", "POL-SEC:structure:011",
          "MTG-1021:structure:000", "MTG-1021:structure:001", "MTG-1021:structure:002",
          "SCN-1024:structure:000", "SCN-1024:structure:001",
          "INC-1027:structure:000", "INC-1027:structure:001", "OPS-04:structure:000", "RPT-1103:structure:003"]
APPROVALS = ["approval:gw-4", "approval:gw-5"]
STATUS = {"approved": "승인", "rejected": "반려", "pending": "진행 중", "approve": "승인", "reject": "반려"}

WRITE = """아래 자료만 보고 "{topic}"에 대한 사내 위키 페이지를 마크다운으로 쓴다.

작성 규칙:
- 자료에 있는 내용만 쓴다. 짐작해서 채우지 않는다.
- 지금 상태와 지난 상태를 나눠 쓴다. 나중에 바뀐 내용은 지금 상태에 넣지 않는다.
- 문장마다 끝에 근거 문서 번호를 [OPS-04]처럼 단다.
- 날짜는 2026-10-28처럼 쓴다.
- 아래 모양을 그대로 따른다.

# {topic}
## 현재 상태
## 바뀐 과정
(날짜순 목록)
## 근거 문서
(문서 번호와 제목, 날짜)

자료:
{src}
"""

ASK = """아래 위키 페이지만 보고 질문에 답한다.
- 답에 쓴 내용마다 문장 끝에 페이지에 적힌 근거 문서 번호를 단다.
- 페이지에 답이 없으면 "자료에서 찾지 못했습니다"라고만 쓴다. 짐작해서 채우지 않는다.
- 두세 문장으로 짧게 쓴다.

위키 페이지:
{page}

질문: {q}"""


def sources() -> list[dict]:
    """[{id, title, date, text}]. 문서는 조각을 순서대로 이어 붙이고, 결재는 상태와 결재선을 글로 바꾼다."""
    from etl.load_pg import DocsStore
    from kg.store import KG
    rows = {r["chunk_id"]: r for r in DocsStore().conn.execute(
        "SELECT c.chunk_id, c.doc_id, c.text, d.title, d.date FROM chunks c JOIN documents d USING (doc_id)"
        " WHERE c.chunk_id = ANY(%s)", (CHUNKS,)).fetchall()}
    if missing := [c for c in CHUNKS if c not in rows]:
        sys.exit(f"조각이 없습니다: {missing}")
    docs: dict[str, dict] = {}
    for c in CHUNKS:
        r = rows[c]
        d = docs.setdefault(r["doc_id"], {"id": r["doc_id"], "title": r["title"], "date": str(r["date"]), "text": ""})
        d["text"] += ("\n\n" if d["text"] else "") + r["text"]
    kg = KG()
    for aid in APPROVALS:
        a = kg.entity(aid)["attrs"]
        lines = [f"신청: {a['created_at'][:10]}", f"상태: {STATUS[a['status']]}", f"결재 끝난 날: {(a.get('decided_at') or '')[:10]}"]
        for e in sorted(kg.edges(src=aid, prop="approver"), key=lambda e: e["attrs"].get("seq", 0)):
            t = e["attrs"]
            lines.append(f"결재자 {kg.entity(e['dst'])['label']}: {STATUS.get(t.get('decision'), '')} {str(t.get('decided_at') or '')[:10]}"
                         + (f", 의견: {t['comment']}" if t.get("comment") else ""))
        key = aid.split(":")[1]
        docs[key] = {"id": key, "title": f"전자결재 {a['title']}", "date": a["created_at"][:10], "text": "\n".join(lines)}
    return sorted(docs.values(), key=lambda d: d["date"])


def chat(prompt: str, n: int) -> tuple[str, str]:
    import httpx

    from common import config
    r = httpx.post(f"{config.OLLAMA_BASE_URL}/api/chat", timeout=600, json={
        "model": config.LLM_MODEL, "stream": False, "messages": [{"role": "user", "content": prompt}],
        "options": {"temperature": 0, "num_ctx": config.LLM_NUM_CTX, "num_predict": n}})
    r.raise_for_status()
    o = r.json()
    return o["message"]["content"].strip(), o.get("done_reason", "")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--page")
    ap.add_argument("--q", default=QUESTION)
    ap.add_argument("--repeat", type=int, default=3)
    a = ap.parse_args()
    out: dict = {"question": a.q}
    if a.page:
        page = Path(a.page).read_text(encoding="utf-8")
    else:
        src = sources()
        prompt = WRITE.format(topic=TOPIC, src="\n\n".join(f"[{d['id']}] {d['title']} (날짜: {d['date']})\n{d['text']}" for d in src))
        t0 = time.time()
        page, why = chat(prompt, 2048)
        out |= {"sources": src, "prompt": prompt, "seconds": round(time.time() - t0, 1), "done_reason": why}
        print(f"[원본] {len(src)}개: {', '.join(d['id'] for d in src)}  ({out['seconds']}초, 끝난 이유 {why})\n")
    out["page"] = page
    print(page)
    out["answers"] = [chat(ASK.format(page=page, q=a.q), 512)[0] for _ in range(a.repeat)]
    print(f"\n질문: {a.q}")
    for n, t in enumerate(out["answers"], 1):
        print(f"\n[답: 위키 페이지만] {n}회\n{t}")
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    f = logs / f"p5_wiki_{time.strftime('%Y%m%d_%H%M%S')}"
    f.with_suffix(".json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    f.with_suffix(".md").write_text(page + "\n", encoding="utf-8")
    print(f"\n남김: {f.name}.md, {f.name}.json")


if __name__ == "__main__":
    main()
