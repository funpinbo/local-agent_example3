r"""5편 (2) 실습: 같은 문서를 여러 청킹 전략으로 잘라 보고, 골든 질문으로 비교한다. 적재된 DB를 읽기만 한다.

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_chunk.py show fixed        # 정보보안 규정 제12조가 어떻게 잘렸나
    .\.venv\Scripts\python.exe steps\p5_chunk.py show structure
    .\.venv\Scripts\python.exe steps\p5_chunk.py cut               # Semantic: 문장 사이 유사도와 자른 곳
    .\.venv\Scripts\python.exe steps\p5_chunk.py compare           # 모든 전략을 골든 질문으로 비교

전략
    fixed        500자마다 자른다
    overlap      500자마다 자르고 앞 조각의 끝 100자를 겹친다
    recursive    줄 → 문장 → 글자 순으로 나누고 500자까지 다시 합친다
    structure    제목(장·조)에서 자르고 제목 경로를 앞에 붙인다 (표는 통째로)
    no-path      structure와 같은 조각에서 제목 경로만 뺀 것
    semantic     이웃한 문장의 유사도가 낮은 곳에서 자른다 (하위 20%)
    parent       structure 조각을 150자 안팎으로 더 잘라 검색하고, 찾으면 원래 조각을 돌려준다

검색은 모두 질문 벡터와의 코사인 유사도 전수 비교다 (색인·키워드 검색 없음).
    recall@5   찾아야 할 근거 중 상위 5개 조각에 들어온 비율의 평균
    MRR        첫 근거가 나온 순위의 역수 평균
    글자수@5   상위 5개 조각을 합친 글자 수의 평균 (모델에게 넘길 양)
    recall@1500자  위에서부터 합쳐 1500자를 넘기 전까지의 조각만 썼을 때

결과: blog/logs/p5_chunk_<시각>.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from etl import chunk as C  # noqa: E402

SIZE, OVERLAP, CHILD, BUDGET, K = 500, 100, 150, 1500, 5
NAMES = ["fixed", "overlap", "recursive", "structure", "no-path", "semantic", "parent"]


# ---------------------------------------------------------------- 문서
def load_docs(source: str) -> list[tuple]:
    """(Parsed, DocMeta) 목록. 폐지된 판은 뺀다."""
    from etl.model import DocMeta, Parsed
    if source == "db":
        from etl.load_pg import DocsStore
        rows = DocsStore().conn.execute(
            "SELECT doc_id, title, status, parsed FROM documents WHERE status <> '폐지' ORDER BY doc_id").fetchall()
        return [(Parsed.from_dict(r["parsed"]), DocMeta(doc_id=r["doc_id"], title=r["title"])) for r in rows]
    import yaml                                     # DB 없이 돌려 볼 때: 파일에서 바로 읽는다 (스캔본 제외)
    from etl.clean import clean
    from etl.extract import discover, parse
    reg = {m["file"]: m for m in yaml.safe_load((ROOT / "corpus" / "manifest.yaml").read_text(encoding="utf-8"))}
    out = []
    for f in discover(ROOT / "corpus"):
        if f.format == "scan" or f.path not in reg or reg[f.path]["id"] == "OPS-03":
            continue
        out.append((clean(parse(ROOT / "corpus", f, None), []), DocMeta(doc_id=reg[f.path]["id"], title=reg[f.path]["title"])))
    return out


# ---------------------------------------------------------------- 전략
def recursive(text: str, size: int = SIZE) -> list[str]:
    """줄 → 문장 → 글자 순으로, size보다 큰 토막만 더 잘게 나눈 뒤 앞에서부터 size까지 합친다."""
    pieces: list[tuple[str, str]] = []                      # (앞 토막과 이을 글자, 토막)
    for line in text.split("\n"):
        if len(line) <= size:
            pieces.append(("\n", line))
            continue
        for i, s in enumerate(C._sentences(line)):
            for j in range(0, len(s), size):
                pieces.append(("\n" if i == j == 0 else " " if j == 0 else "", s[j: j + size]))
    out, cur = [], ""
    for sep, p in pieces:
        if cur and len(cur) + len(sep) + len(p) > size:
            out.append(cur)
            cur = p
        else:
            cur = cur + sep + p if cur else p
    return out + ([cur] if cur else [])


def children(c, size: int = CHILD) -> list[str]:
    if c.kind == "table":
        head, *rows = c.body.split("\n")
        return [f"{head}\n{r}" for r in rows] or [head]
    out, cur = [], ""
    for s in [x for line in c.body.split("\n") for x in C._sentences(line)]:
        if cur and len(cur) + len(s) > size:
            out.append(cur)
            cur = ""
        cur = (cur + " " + s).strip()
    return out + ([cur] if cur else [])


def make(name: str, p, m, emb) -> list[dict]:
    """[{doc, no, text(돌려줄 글), keys(검색할 글 목록), body}]"""
    flat = "\n".join(b.as_text() for b in p.blocks if b.kind != "heading" or b.level > 0)
    if name in ("fixed", "overlap"):
        texts = [c.text for c in C.fixed(p, m, SIZE, OVERLAP if name == "overlap" else 0)]
        rows = [(t, [t]) for t in texts]
    elif name == "recursive":
        rows = [(t, [t]) for t in recursive(flat)]
    elif name == "semantic":
        rows = [(c.body, [c.body]) for c in C.semantic(p, m, emb)]
    else:
        cs = C.structure(p, m)
        if name == "structure":
            rows = [(c.text, [c.text]) for c in cs]
        elif name == "no-path":
            rows = [(c.body, [c.body]) for c in cs]
        else:
            rows = [(c.text, [c.text[: len(c.text) - len(c.body)] + k for k in children(c)]) for c in cs]
    return [{"doc_id": m.doc_id, "no": i, "text": t, "keys": k} for i, (t, k) in enumerate(rows) if t.strip()]


# ---------------------------------------------------------------- 비교
def compare(docs, emb, names: list[str]) -> dict:
    import numpy as np
    import yaml

    from rag.evaluate import GOLDEN, found
    qs = [q for q in yaml.safe_load(GOLDEN.read_text(encoding="utf-8")) if q["gold"]]
    qv = np.array(emb([q["q"] for q in qs]))
    out = {"questions": len(qs), "docs": len(docs), "embedder": emb.name, "strategies": {}}
    for name in names:
        t0 = time.perf_counter()
        chunks = [c for p, m in docs for c in make(name, p, m, emb)]
        t_cut = time.perf_counter() - t0
        keys = [(i, k) for i, c in enumerate(chunks) for k in c["keys"]]
        kv = np.array(emb([k for _, k in keys]))
        sims = qv @ kv.T
        rows = []
        for q, sim in zip(qs, sims):
            order = list(dict.fromkeys(keys[j][0] for j in np.argsort(-sim, kind="stable")))
            top = [chunks[i] for i in order[:K]]
            got = [any(found(it, c) for c in top) for it in q["gold"]]
            first = next((r for r, i in enumerate(order, 1) if any(found(it, chunks[i]) for it in q["gold"])), None)
            fit, used = [], 0
            for i in order:
                if fit and used + len(chunks[i]["text"]) > BUDGET:
                    break
                fit.append(chunks[i])
                used += len(chunks[i]["text"])
            got_b = [any(found(it, c) for c in fit) for it in q["gold"]]
            possible = [any(found(it, c) for c in chunks) for it in q["gold"]]
            rows.append({"id": q["id"], "type": q["type"], "q": q["q"], "recall": sum(got) / len(got),
                         "recall_budget": sum(got_b) / len(got_b), "rr": 1 / first if first and first <= K else 0.0,
                         "first": first, "possible": sum(possible) / len(possible),
                         "chars": sum(len(c["text"]) for c in top), "n_budget": len(fit),
                         "top": [f"{c['doc_id']}:{c['no']}" for c in top]})
        mean = lambda k: sum(r[k] for r in rows) / len(rows)  # noqa: E731
        out["strategies"][name] = {
            "chunks": len(chunks), "avg_chars": round(sum(len(c["text"]) for c in chunks) / len(chunks)), "vectors": len(keys),
            "recall": round(mean("recall"), 3), "mrr": round(mean("rr"), 3), "chars5": round(mean("chars")),
            "recall_budget": round(mean("recall_budget"), 3), "possible": round(mean("possible"), 3),
            "cut_seconds": round(t_cut, 2), "rows": rows}
        print(f"  {name} 끝", file=sys.stderr)
    return out


def w(s, n: int, right: bool = False) -> str:
    """한글을 두 칸으로 세어 폭을 맞춘다."""
    s = str(s)
    pad = " " * max(0, n - sum(2 if ord(ch) > 0x1100 else 1 for ch in s))
    return pad + s if right else s + pad


def print_compare(o: dict) -> None:
    print(f"문서 {o['docs']}개, 골든 질문 {o['questions']}개, 임베딩 {o['embedder']}\n")
    cols = [("조각 수", "chunks"), ("평균 글자", "avg_chars"), ("recall@5", "recall"), ("MRR", "mrr"), ("글자수@5", "chars5"),
            ("recall@1500자", "recall_budget"), ("자르는 시간(초)", "cut_seconds")]
    widths = [max(9, sum(2 if ord(ch) > 0x1100 else 1 for ch in t) + 2) for t, _ in cols]
    print(w("전략", 11) + "".join(w(t, n, True) for (t, _), n in zip(cols, widths)))
    print("-" * (11 + sum(widths)))
    for name, r in o["strategies"].items():
        cells = [f"{r[k]:.3f}" if k in ("recall", "mrr", "recall_budget") else r[k] for _, k in cols]
        print(w(name, 11) + "".join(w(c, n, True) for c, n in zip(cells, widths)))
    names = list(o["strategies"])
    print("\n전략마다 결과가 다른 질문 (상위 5개에서 찾은 근거: O 모두, △ 일부, X 없음)\n")
    print(w("", 5) + "".join(w(n, 11) for n in names) + "질문")
    for i, base in enumerate(o["strategies"][names[0]]["rows"]):
        rs = [o["strategies"][n]["rows"][i]["recall"] for n in names]
        if len(set(rs)) > 1:
            print(w(base["id"], 5) + "".join(w("O" if r == 1 else "X" if r == 0 else "△", 11) for r in rs) + base["q"][:34])


# ---------------------------------------------------------------- 보기
def show(docs, emb, name: str, doc: str, find: str, after: int) -> None:
    p, m = next(x for x in docs if x[1].doc_id == doc)
    cs = make(name, p, m, emb)
    from rag.golden_check import norm
    at = next((i for i, c in enumerate(cs) if norm(find) in norm(c["text"])), None)
    if at is None:
        sys.exit(f"'{find}'가 온전히 들어 있는 조각이 없습니다")
    print(f"[{name}] {m.title}: 조각 {len(cs)}개 중 '{find}'가 있는 곳부터\n")
    for c in cs[at: at + after]:
        print(f"───── 조각 {c['no']} ({len(c['text'])}자) " + "─" * 40)
        print(c["text"])
        if name == "parent":
            print(f"  └ 검색에 쓰는 작은 조각 {len(c['keys'])}개")
            for k in c["keys"][:8]:
                print("     · " + k.split("\n", 1)[1].replace("\n", " / ")[:90])
        print()


def cut(docs, emb, doc: str, find: str, n: int, percentile: float = 0.2) -> None:
    """etl/chunk.py의 semantic과 같은 계산을 문장마다 보여 준다."""
    p, m = next(x for x in docs if x[1].doc_id == doc)
    units = []
    for b in p.blocks:
        if b.kind != "heading":
            units += [C._table_text(b.rows)] if b.kind == "table" else C._sentences(b.text)
    v = emb(units)
    sims = [sum(a * b for a, b in zip(v[i], v[i + 1])) for i in range(len(v) - 1)]
    line = sorted(sims)[int(len(sims) * percentile)]
    at = max(0, next((i for i, u in enumerate(units) if find in u), 0) - 3)
    print(f"[semantic] {m.title}: 문장·표 {len(units)}개, 유사도 {line:.3f} 이하에서 자른다\n")
    for i in range(at, min(at + n, len(units))):
        print("  " + units[i].replace("\n", " ")[:76])
        if i < len(sims):
            print(f"        {sims[i]:.3f}" + ("  ✂ ─────────────── 자름" if sims[i] <= line else ""))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["show", "cut", "compare"])
    ap.add_argument("strategy", nargs="?", choices=NAMES, default="fixed")
    ap.add_argument("--doc", default="POL-SEC")
    ap.add_argument("--find", default="로그 종류")
    ap.add_argument("--after", type=int, default=2, help="몇 조각을 보여 줄까")
    ap.add_argument("--lines", type=int, default=14)
    ap.add_argument("--embedder", default="ollama")
    ap.add_argument("--source", choices=["db", "files"], default="db")
    a = ap.parse_args()
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from etl import embed
    docs, emb = load_docs(a.source), embed.get(a.embedder)
    if a.mode == "show":
        return show(docs, emb, a.strategy, a.doc, a.find, a.after)
    if a.mode == "cut":
        return cut(docs, emb, a.doc, a.find, a.lines)
    out = compare(docs, emb, NAMES)
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    f = logs / f"p5_chunk_{time.strftime('%Y%m%d_%H%M%S')}.json"
    f.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print_compare(out)
    print(f"\n남김: {f.name}")


if __name__ == "__main__":
    main()
