r"""5편 (3) 실습: 적재한 조각을 여러 방법으로 찾아 보고, 찾은 조각을 근거로 KANANA가 답하게 한다. DB는 읽기만 한다.

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_rag.py bm25 q01          # 단어마다 IDF와 조각별 BM25 점수
    .\.venv\Scripts\python.exe steps\p5_rag.py find q30          # BM25, 벡터, 두 결과를 RRF로 합친 순위
    .\.venv\Scripts\python.exe steps\p5_rag.py metric            # 코사인, 내적, L2로 찾은 결과가 같은지
    .\.venv\Scripts\python.exe steps\p5_rag.py rerank q23        # 리랭킹 전과 후의 순위
    .\.venv\Scripts\python.exe steps\p5_rag.py rewrite q28       # KANANA가 바꿔 쓴 검색어와 결과
    .\.venv\Scripts\python.exe steps\p5_rag.py compare           # 모든 방법을 골든 질문으로 비교
    .\.venv\Scripts\python.exe steps\p5_rag.py answer "질문"     # 찾은 조각을 넣고 답하기 (--no-context: 조각 없이)
    .\.venv\Scripts\python.exe steps\p5_rag.py answers           # 골든 질문 전체에 답하고 근거 번호 확인

질문 자리에는 rag/golden.yaml의 번호(q01)나 문장을 그대로 넣는다.
크로스 인코더(BAAI/bge-reranker-v2-m3)는 torch와 transformers가 필요하다. 다른 가상환경에 있으면 --ce-python으로 그 파이썬을 적는다.
결과: blog/logs/p5_rag_<모드>_<시각>.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

K, POOL, NEAR_K = 5, 15, 3
CE_MODEL = "BAAI/bge-reranker-v2-m3"

ANSWER_PROMPT = """아래 자료만 보고 질문에 답한다.
- 답에 쓴 내용마다 문장 끝에 자료 번호를 [1]처럼 단다.
- 자료에 답이 없으면 "자료에서 찾지 못했습니다"라고만 쓴다. 짐작해서 채우지 않는다.
- 두세 문장으로 짧게 쓴다.

자료:
{ctx}

질문: {q}"""
# no-refuse: '답이 없으면' 줄을 지운 것. dated: 조각마다 문서 이름과 날짜를 붙이고 날짜를 보라는 줄을 더한 것
PROMPTS = {"base": ANSWER_PROMPT,
           "no-refuse": "\n".join(s for s in ANSWER_PROMPT.split("\n") if "답이 없으면" not in s),
           "dated": ANSWER_PROMPT.replace("- 두세 문장으로", "- 자료끼리 내용이 다르면 날짜가 늦은 자료를 지금 상태로 본다. "
                                          "기본값과 지금 상태가 다르면 둘 다 적는다.\n- 두세 문장으로")}
NOT_FOUND = "찾지 못했"
# golden.yaml을 만들 때 빠뜨린 정답. 10월 운영 보고서에도 같은 내용이 있다 (항목 0의 대안으로 더한다)
MORE_GOLD = {"q06": [{"doc": "RPT-1103", "all": ["60일로 다시 신청해 10/28 승인"]}],
             "q22": [{"doc": "RPT-1103", "all": ["10/08", "메모리 부족으로 중단", "0.95"]}]}


# ---------------------------------------------------------------- 크로스 인코더 (다른 파이썬에서 돌 수 있게 표준 입출력으로 주고받는다)
def ce_worker(model: str) -> None:
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    tok = AutoTokenizer.from_pretrained(model)
    net = AutoModelForSequenceClassification.from_pretrained(model).to(dev).eval()
    print(json.dumps({"ready": dev}), flush=True)
    for line in sys.stdin:
        o = json.loads(line)
        with torch.no_grad():
            x = tok([[o["q"], t] for t in o["texts"]], padding=True, truncation=True, max_length=1024, return_tensors="pt").to(dev)
            s = torch.sigmoid(net(**x).logits.view(-1).float()).tolist()
        print(json.dumps(s), flush=True)


class CrossEncoder:
    """질문과 조각을 한 쌍으로 넣어 관련도를 0~1로 받는다."""

    def __init__(self, python: str, model: str = CE_MODEL):
        self.p = subprocess.Popen([python, "-X", "utf8", str(Path(__file__).resolve()), "_ce", model], text=True,
                                  encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        first = self.p.stdout.readline()
        if not first:
            sys.exit("크로스 인코더를 띄우지 못했습니다 (torch, transformers가 있는 파이썬을 --ce-python으로 적으세요)")
        self.device, self.calls, self.seconds = json.loads(first)["ready"], 0, 0.0

    def rerank(self, q: str, hits: list[dict], k: int) -> list[dict]:
        t0 = time.perf_counter()
        self.p.stdin.write(json.dumps({"q": q, "texts": [h["text"] for h in hits]}) + "\n")
        self.p.stdin.flush()
        s = json.loads(self.p.stdout.readline())
        self.calls += 1
        self.seconds += time.perf_counter() - t0
        return [{**hits[i], "score": s[i], "before": i + 1} for i in sorted(range(len(hits)), key=lambda i: -s[i])][:k]


# ---------------------------------------------------------------- 검색 방법
class Methods:
    """rag/evaluate.py가 부르는 search(q, method, k)에 리랭킹과 멀티 쿼리를 얹는다."""

    def __init__(self, sr, ce=None, llm=None):
        self.sr, self.ce, self.llm = sr, ce, llm
        self.alts: dict[str, list[str]] = {}

    def queries(self, q: str) -> list[str]:
        if q not in self.alts:
            self.alts[q] = self.llm.rewrite(q)
        return self.alts[q]

    def widen(self, hits: list[dict]) -> list[dict]:
        """찾은 조각마다 같은 문서의 바로 앞뒤 조각을 붙인다. 이미 있는 조각은 다시 넣지 않는다."""
        by_doc: dict[str, list[dict]] = {}
        for r in self.sr.chunks():
            by_doc.setdefault(r["doc_id"], []).append(r)
        out, seen = [], set()
        for h in hits:
            rows = by_doc[h["doc_id"]]
            i = next(n for n, r in enumerate(rows) if r["chunk_id"] == h["chunk_id"])
            for r in rows[max(0, i - 1): i + 2]:
                if r["chunk_id"] not in seen:
                    seen.add(r["chunk_id"])
                    out.append(h if r["chunk_id"] == h["chunk_id"] else r)
        return out

    def search(self, q: str, method: str = "hybrid", k: int = K) -> list[dict]:
        if method.endswith("+near"):
            return self.widen(self.search(q, method[:-5], NEAR_K))
        if method in ("bm25", "pgvector", "hybrid", "graph"):
            return self.sr.search(q, method, k)
        if method.startswith("multi"):
            from rag.rerank import multi_query
            pool = multi_query(self.sr, self.queries(q), "hybrid", POOL if "+" in method else k)
        else:
            pool = self.sr.search(q, "hybrid", POOL)
        if method.endswith("+cross"):
            return self.ce.rerank(q, pool, k)
        if method.endswith("+kanana"):
            return self.llm.rerank(q, pool, k)
        return pool[:k]


LABEL = {"bm25": "BM25", "pgvector": "벡터", "hybrid": "Hybrid", "graph": "Hybrid + 그래프", "hybrid+kanana": "Hybrid → KANANA 리랭킹",
         "hybrid+cross": "Hybrid → 크로스 인코더", "multi": "Multi-query", "multi+cross": "Multi-query → 크로스 인코더",
         "hybrid+near": "Hybrid 3개 + 앞뒤 조각", "hybrid+cross+near": "크로스 인코더 3개 + 앞뒤 조각"}


# ---------------------------------------------------------------- 출력 도우미
def wide(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def w(s, n: int, right: bool = False) -> str:
    """한글을 두 칸으로 세어 폭을 맞춘다."""
    s = str(s)
    pad = " " * max(0, n - sum(wide(ch) for ch in s))
    return pad + s if right else s + pad


def cut(s: str, n: int) -> str:
    out, width = "", 0
    for ch in s:
        width += wide(ch)
        if width > n:
            return out + "…"
        out += ch
    return out


def where(h: dict, n: int = 58) -> str:
    path = h.get("heading_path") or []
    return cut(f"{h['doc_id']}  {h.get('title') or ''}" + (f" > {path[-1]}" if path else ""), n)


def mark(h: dict, gold: list | None) -> str:
    from rag.evaluate import found
    return "O" if gold and any(found(it, h) for it in gold) else " "


# ---------------------------------------------------------------- 모드
def bm25(sr, q: str, gold) -> None:
    from etl.load_pg import fts_tokens
    from rag.search import B, K1
    hits = sr.search(q, "bm25", 3)
    toks, tfs, df, avgdl = sr._bm25
    n, row_of = len(toks), {r["chunk_id"]: i for i, r in enumerate(sr.chunks())}
    idf = lambda t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))  # noqa: E731
    qt = [t for t in dict.fromkeys(fts_tokens(q).split())]
    print(f"질문: {q}\n조각 {n}개, 조각의 평균 길이 {avgdl:.0f}토큰\n")
    print(w("질문의 토큰", 13) + w("나온 조각 수", 12, True) + "IDF".rjust(8))
    print("-" * 34)
    for t in sorted(qt, key=lambda t: idf(t) if df[t] else 99):
        print(w(t, 13) + w(df[t] or "없음", 12, True) + (f"{idf(t):.2f}" if df[t] else "-").rjust(8))
    for rank, h in enumerate(hits, 1):
        i = row_of[h["chunk_id"]]
        part = {t: idf(t) * tfs[i][t] * (K1 + 1) / (tfs[i][t] + K1 * (1 - B + B * len(toks[i]) / avgdl)) for t in qt if t in tfs[i]}
        print(f"\n{rank}위 {mark(h, gold)} {h['score']:.2f}점  {where(h, 70)}  ({len(toks[i])}토큰)")
        print("     " + ", ".join(f"{t} {s:.2f}(×{tfs[i][t]})" for t, s in sorted(part.items(), key=lambda x: -x[1])[:7]))


def find(sr, q: str, gold, k: int = K) -> dict:
    from rag.search import RRF_K
    a, b, h = sr.search(q, "bm25", k * 4), sr.search(q, "pgvector", k * 4), sr.search(q, "hybrid", k)
    print(f"질문: {q}\n(O = 답의 근거가 들어 있는 조각)\n")
    for name, hits in (("BM25", a), ("벡터 (코사인 유사도)", b)):
        print(f"[{name}]")
        for r, x in enumerate(hits[:k], 1):
            print(f" {r}위 {mark(x, gold)} {float(x['score']):7.3f}  {where(x, 76)}")
        at = next((r for r, x in enumerate(hits, 1) if mark(x, gold) == "O"), None)
        if gold and (at is None or at > k):
            print(f"      근거는 {f'{at}위' if at else f'{k * 4}위 안에 없음'}")
        print()
    ra = {x["chunk_id"]: r for r, x in enumerate(a, 1)}
    rb = {x["chunk_id"]: r for r, x in enumerate(b, 1)}
    print(f"[Hybrid: 1/({RRF_K}+순위)를 더한 값]")
    print("       " + w("BM25", 7, True) + w("벡터", 7, True) + w("RRF", 9, True))
    for r, x in enumerate(h, 1):
        c = x["chunk_id"]
        f = lambda d: f"{d[c]}위" if c in d else "-"  # noqa: E731
        print(f" {r}위 {mark(x, gold)} " + w(f(ra), 7, True) + w(f(rb), 7, True) + f"{x['score']:9.4f}  {where(x, 62)}")
    return {"bm25": [x["chunk_id"] for x in a], "vector": [x["chunk_id"] for x in b], "hybrid": [x["chunk_id"] for x in h]}


def metric(sr, qs: list[dict], emb) -> dict:
    import numpy as np
    rows = [r for r in sr.chunks() if r.get("status") != "폐지"]
    d, v = np.array(emb([r["text"] for r in rows])), np.array(emb([q["q"] for q in qs]))
    dot = v @ d.T
    cos = dot / (np.linalg.norm(v, axis=1)[:, None] * np.linalg.norm(d, axis=1)[None])
    l2 = np.sqrt(np.maximum(0, (v ** 2).sum(1)[:, None] + (d ** 2).sum(1)[None] - 2 * dot))
    top = lambda m, i: list(np.argsort(m[i], kind="stable")[:K])  # noqa: E731
    same = {"내적": sum(top(-cos, i) == top(-dot, i) for i in range(len(qs))), "L2 거리": sum(top(-cos, i) == top(l2, i) for i in range(len(qs)))}
    norms = np.linalg.norm(np.vstack([d, v]), axis=1)
    print(f"조각 {len(rows)}개와 질문 {len(qs)}개의 벡터 길이: 최소 {norms.min():.4f}, 최대 {norms.max():.4f}\n")
    print(f"질문: {qs[0]['q']}\n")
    print(w("", 5) + w("코사인", 9, True) + w("내적", 9, True) + w("L2 거리", 10, True) + "  조각")
    for r, j in enumerate(top(-cos, 0), 1):
        print(f" {r}위 " + f"{cos[0, j]:9.4f}{dot[0, j]:9.4f}{l2[0, j]:10.4f}  {where(rows[j], 60)}")
    print("\n코사인과 상위 5개의 순서까지 같은 질문")
    for n, s in same.items():
        print(f"  {w(n, 8)} {s}/{len(qs)}")
    return {"same": same, "norm": [float(norms.min()), float(norms.max())]}


def rerank(m: Methods, q: str, gold) -> dict:
    pool = m.sr.search(q, "hybrid", POOL)
    print(f"질문: {q}\n(O = 답의 근거가 들어 있는 조각)\n\n[Hybrid 상위 {POOL}개]")
    for r, x in enumerate(pool, 1):
        print(f" {r:>2}위 {mark(x, gold)} {where(x, 84)}")
    out = {"pool": [x["chunk_id"] for x in pool]}
    if m.ce:
        hits = m.ce.rerank(q, pool, K)
        print("\n[크로스 인코더로 다시 정렬]        관련도  원래 순위")
        for r, x in enumerate(hits, 1):
            print(f" {r:>2}위 {mark(x, gold)} {x['score']:7.4f}  {w(str(x['before']) + '위 →', 8, True)}  {where(x, 66)}")
        out["cross"] = [(x["chunk_id"], x["score"], x["before"]) for x in hits]
    if m.llm:
        hits = m.llm.rerank(q, pool, K)
        pos = {x["chunk_id"]: r for r, x in enumerate(pool, 1)}
        print("\n[KANANA에게 순서를 정하게 함]")
        for r, x in enumerate(hits, 1):
            print(f" {r:>2}위 {mark(x, gold)} {w(str(pos[x['chunk_id']]) + '위 →', 17, True)}  {where(x, 66)}")
        out["kanana"] = [x["chunk_id"] for x in hits]
    return out


def rewrite(m: Methods, q: str, gold) -> dict:
    qs = m.queries(q)
    print(f"질문: {q}\n(O = 답의 근거가 들어 있는 조각)\n")
    for i, x in enumerate(qs):
        hits = m.sr.search(x, "hybrid", K * 2)
        at = next((r for r, h in enumerate(hits, 1) if mark(h, gold) == "O"), None)
        print(f"[{'원래 질문' if i == 0 else f'바꾼 질문 {i}'}] {x}\n      근거: {f'{at}위' if at else '10위 안에 없음'}")
        for r, h in enumerate(hits[:3], 1):
            print(f"  {r}위 {mark(h, gold)} {where(h, 80)}")
        print()
    print("[합친 결과]")
    hits = m.search(q, "multi", K)
    for r, h in enumerate(hits, 1):
        print(f"  {r}위 {mark(h, gold)} {where(h, 80)}")
    return {"queries": qs, "multi": [h["chunk_id"] for h in hits]}


def compare(m: Methods, qs: list[dict]) -> dict:
    from rag.evaluate import evaluate
    names = ["bm25", "pgvector", "hybrid", "graph"]
    names += ["multi", "hybrid+kanana"] if m.llm else []
    names += ["hybrid+cross"] if m.ce else []
    names += ["multi+cross"] if m.ce and m.llm else []
    names += ["hybrid+near"] + (["hybrid+cross+near"] if m.ce else [])
    res, sec = {}, {}
    m.search(qs[0]["q"], "hybrid", K)                   # 색인과 임베딩 모델을 먼저 준비해 둔다
    if m.ce:
        m.ce.rerank(qs[0]["q"], m.sr.chunks()[:POOL], K)
    if m.llm:
        m.llm.rewrite(qs[0]["q"])
    size = {r["chunk_id"]: len(r["text"]) for r in m.sr.chunks()}
    chars = {}
    for n in names:
        m.sr._qvecs.clear()                             # 질문 임베딩과 쿼리 재작성 시간도 방법마다 똑같이 잰다
        m.alts.clear()
        t0 = time.perf_counter()
        res[n] = evaluate(m, [n], K, qs)[n]
        sec[n] = (time.perf_counter() - t0) / len(qs)
        chars[n] = sum(size[c] for r in res[n]["rows"] for c in r["top"]) / len(qs)
        print(f"  {n} 끝", file=sys.stderr)
    print(f"조각 {len(m.sr.chunks())}개, 골든 질문 {len(qs)}개\n")
    print(w("방법", 32) + w("recall", 10, True) + w("MRR", 8, True) + w("글자 수", 10, True) + w("질문당 시간(초)", 18, True))
    print("-" * 78)
    for n in names:
        print(w(LABEL[n], 32) + f"{res[n]['recall']:10.3f}{'-' if n.endswith('+near') else format(res[n]['mrr'], '.3f'):>8}{chars[n]:10.0f}{sec[n]:18.2f}")
    print("\n방법마다 결과가 다른 질문 (넘긴 조각에서 찾은 근거: O 모두, △ 일부, X 없음)\n")
    short = {"bm25": "BM25", "pgvector": "벡터", "hybrid": "Hybrid", "graph": "그래프", "multi": "Multi", "hybrid+kanana": "KANANA",
             "hybrid+cross": "Cross", "multi+cross": "M+Cross",
             "hybrid+near": "H+앞뒤", "hybrid+cross+near": "C+앞뒤"}
    print(w("", 5) + "".join(w(short[n], 8) for n in names) + "질문")
    byid = {q["id"]: q["q"] for q in qs}
    for i, r in enumerate(res[names[0]]["rows"]):
        rs = [res[n]["rows"][i]["recall"] for n in names]
        if len(set(rs)) > 1 or rs[0] < 1:
            print(w(r["id"], 5) + "".join(w("O" if x == 1 else "X" if x == 0 else "△", 8) for x in rs) + cut(byid[r["id"]], 40))
    return {"seconds": sec, "chars": chars, "results": res, "rewrites": m.alts}


# ---------------------------------------------------------------- 답하기
def generate(prompt: str) -> str:
    import httpx

    from common import config
    r = httpx.post(f"{config.OLLAMA_BASE_URL}/api/chat", timeout=600, json={
        "model": config.LLM_MODEL, "stream": False, "messages": [{"role": "user", "content": prompt}],
        "options": {"temperature": 0, "num_ctx": config.LLM_NUM_CTX, "num_predict": 512}})
    r.raise_for_status()
    return r.json()["message"]["content"].strip()


def sentences(answer: str) -> list[str]:
    """줄과 마침표로 문장을 나눈다. '…입니다. [1]'처럼 마침표 뒤에 온 번호는 앞 문장에 붙인다.
    번호 뒤에 글이 이어지면('[2] 자료에 따르면 …') 다음 문장의 번호로 보고, 앞 문장에 번호가 없을 때만 앞에 붙인다."""
    out = []
    for line in answer.split("\n"):
        parts: list[str] = []
        for s in re.split(r"(?<=[.!?])\s+", line.strip()):
            m = re.match(r"((?:\[[\d,\s]+\][\s,.]*)+)(.*)", s)
            if m and parts and (not m[2] or (not re.search(r"\[\d", parts[-1]) and re.search(r"\s$", m[1]) and not m[2].startswith("자료"))):
                parts[-1] += " " + m[1].strip()
                s = m[2]
            if s:
                parts.append(s)
        out += parts
    return out


def check(answer: str, hits: list[dict], gold=None) -> dict:
    """근거 번호가 넣어 준 자료 안에 있는지, 문장에 적힌 숫자가 그 자료에 있는지 본다."""
    squash = lambda s: re.sub(r"[\s,]", "", s)  # noqa: E731
    refs = list(dict.fromkeys(int(n) for g in re.findall(r"\[([\d,\s]+)\]", answer) for n in re.findall(r"\d+", g)))
    good = [n for n in refs if 1 <= n <= len(hits)]
    missing = []
    for sent in sentences(answer):
        ns = [int(n) for g in re.findall(r"\[([\d,\s]+)\]", sent) for n in re.findall(r"\d+", g) if 1 <= int(n) <= len(hits)]
        src = squash(" ".join(hits[n - 1]["text"] for n in ns))
        for num in re.findall(r"\d[\d,.]*\d|\d", re.sub(r"\[[\d,\s]+\]", "", sent)):
            if ns and squash(num) not in src:
                missing.append(num)
    return {"refs": refs, "unknown": [n for n in refs if n not in good], "numbers_missing": missing,
            "cited_gold": bool(gold) and any(mark(hits[n - 1], gold) == "O" for n in good),
            "gold_in_context": bool(gold) and any(mark(h, gold) == "O" for h in hits), "refused": NOT_FOUND in answer}


def doc_info(m: Methods) -> dict:
    """문서마다 제목과 날짜. dated 지시문에서 조각 앞에 붙인다."""
    if not hasattr(m, "info"):
        m.info = {r["doc_id"]: (r["title"], r["date"]) for r in m.sr.store.conn.execute("SELECT doc_id, title, date FROM docs.documents").fetchall()}
    return m.info


def answer(m: Methods, q: str, method: str, gold=None, context: bool = True, quiet: bool = False, prompt: str = "base") -> dict:
    if not context:
        a = generate(f"{q}\n두세 문장으로 짧게 답한다.")
        print(f"질문: {q}\n자료 없이 물었을 때\n\n{a}")
        return {"q": q, "context": [], "answer": a}
    hits = m.search(q, method, K)
    dates = {}
    if prompt == "dated":
        info = doc_info(m)
        dates = {h["doc_id"]: info[h["doc_id"]][1] for h in hits}
        hits = [{**h, "text": f"(문서: {info[h['doc_id']][0]}, 날짜: {info[h['doc_id']][1]})\n{h['text']}"} for h in hits]
    ctx = "\n\n".join(f"[{i}] {h['text']}" for i, h in enumerate(hits, 1))
    a = generate(PROMPTS[prompt].format(ctx=ctx, q=q))
    c = check(a, hits, gold)
    if not quiet:
        print(f"질문: {q}\n\n[모델에게 넘긴 자료] {LABEL[method]}, {len(ctx)}자")
        for i, h in enumerate(hits, 1):
            print(f"  [{i}] {w(where(h, 76), 78)}{dates[h['doc_id']]}" if dates else f"  [{i}] {where(h, 84)}")
        print(f"\n[답]\n{a}\n\n[근거 확인]")
        print(f"  답에 적힌 번호: {', '.join(map(str, c['refs'])) or '없음'}")
        print(f"  넘기지 않은 번호: {', '.join(map(str, c['unknown'])) or '없음'}")
        print(f"  근거 조각에 없는 숫자: {', '.join(c['numbers_missing']) or '없음'}")
    return {"q": q, "prompt": prompt, "context": [h["chunk_id"] for h in hits], "answer": a, "check": c}


def answers(m: Methods, qs: list[dict], method: str, prompt: str = "base") -> dict:
    rows = []
    for q in qs:
        r = answer(m, q["q"], method, q["gold"], quiet=True, prompt=prompt)
        rows.append({"id": q["id"], "type": q["type"], "expected": q.get("answer"), **r})
        print(f"  {q['id']}", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    has = [r for r in rows if r["type"] != "none"]
    none = [r for r in rows if r["type"] == "none"]
    inn, out = [r for r in has if r["check"]["gold_in_context"]], [r for r in has if not r["check"]["gold_in_context"]]
    n = lambda rs, k: sum(bool(r["check"][k]) for r in rs)  # noqa: E731
    print(f"검색: {LABEL[method]}, 답: KANANA, 골든 질문 {len(rows)}개\n")
    print(f"근거가 넘긴 자료에 있던 질문 {len(inn)}개")
    print(f"   근거 조각의 번호를 단 답      {n(inn, 'cited_gold')}")
    print(f"   찾지 못했다고 한 답           {n(inn, 'refused')}")
    print(f"근거가 넘긴 자료에 없던 질문 {len(out)}개")
    print(f"   찾지 못했다고 한 답           {n(out, 'refused')}")
    print(f"문서에 답이 없는 질문 {len(none)}개")
    print(f"   찾지 못했다고 한 답           {n(none, 'refused')}")
    print(f"\n번호를 하나도 달지 않은 답       {sum(not r['check']['refs'] and not r['check']['refused'] for r in rows)}")
    print(f"넘기지 않은 번호를 단 답         {n(rows, 'unknown')}")
    print(f"근거 조각에 없는 숫자를 쓴 답    {n(rows, 'numbers_missing')}")
    return {"method": method, "prompt": prompt, "rows": rows}


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "_ce":
        return ce_worker(sys.argv[2])
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["bm25", "find", "metric", "rerank", "rewrite", "compare", "answer", "answers"])
    ap.add_argument("question", nargs="?", default="q01")
    ap.add_argument("--method", default="hybrid", choices=list(LABEL))
    ap.add_argument("--prompt", default="base", choices=list(PROMPTS), help="answer, answers에서 쓰는 지시문")
    ap.add_argument("--no-context", action="store_true")
    ap.add_argument("--no-llm", action="store_true", help="KANANA를 쓰는 방법은 뺀다")
    ap.add_argument("--ce-python", help="torch, transformers가 있는 파이썬. 없으면 크로스 인코더를 뺀다")
    ap.add_argument("--embedder", default="ollama")
    a = ap.parse_args()
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    import yaml

    from etl import embed
    from etl.load_pg import DocsStore
    from kg.store import KG
    from rag.evaluate import GOLDEN
    from rag.rerank import LLMReranker
    from rag.search import Searcher
    qs = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    for x in qs:
        if x["id"] in MORE_GOLD:
            x["gold"][0]["any"] += MORE_GOLD[x["id"]]
    hit = next((x for x in qs if x["id"] == a.question), None)
    q, gold = (hit["q"], hit["gold"]) if hit else (a.question, None)
    has = [x for x in qs if x["gold"]]
    emb = embed.get(a.embedder)
    sr = Searcher(DocsStore(), emb, "structure", kg=KG())
    need_ce = a.mode in ("rerank", "compare") or "+cross" in a.method
    ce = CrossEncoder(a.ce_python) if a.ce_python and need_ce else None
    m = Methods(sr, ce, None if a.no_llm else LLMReranker())
    out = {"bm25": lambda: bm25(sr, q, gold), "find": lambda: find(sr, q, gold), "metric": lambda: metric(sr, has, emb),
           "rerank": lambda: rerank(m, q, gold), "rewrite": lambda: rewrite(m, q, gold), "compare": lambda: compare(m, has),
           "answer": lambda: answer(m, q, a.method, gold, not a.no_context, prompt=a.prompt),
           "answers": lambda: answers(m, qs, a.method, a.prompt)}[a.mode]()
    if out:
        logs = ROOT / "blog" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        f = logs / f"p5_rag_{a.mode}_{hit['id'] if hit else 'q'}_{time.strftime('%Y%m%d_%H%M%S')}.json"
        f.write_text(json.dumps({"question": q, **out}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        if a.mode in ("compare", "answers"):
            print(f"\n남김: {f.name}")


if __name__ == "__main__":
    main()
