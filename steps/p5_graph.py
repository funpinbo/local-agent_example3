r"""5편 (4) 실습: 규칙으로 만든 그래프 위에 KANANA가 이은 관계를 얹고, 정답 그래프와 비교한다.

    $env:PYTHONIOENCODING="utf-8"
    .\.venv\Scripts\python.exe steps\p5_graph.py            # 규칙만 → + 모델, 무엇이 늘고 무엇을 걸렀나
    .\.venv\Scripts\python.exe steps\p5_graph.py --rules    # 모델 없이 지금 그래프만 정답과 비교

먼저 steps\p5_etl.py로 적재해 둔다. 문서는 다시 읽지 않고(바뀐 파일이 없으므로) 문서마다 모델을 한 번씩 부른다.
모델이 낸 관계는 네 겹으로 거른다(etl/llm_extract.py): 관계 이름, 후보 id, 도메인·레인지, 근거 구절이 원문에 있는지.
통과한 관계는 extractor=llm:kanana, confidence=0.6으로 그래프에 들어가고, DB 트리거가 한 번 더 검사한다.

결과: blog/logs/p5_graph_<시각>.json · .md
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def snapshot(kg, gold) -> dict:
    from kg.evaluate import ask, compare
    c = compare(gold, kg.triples())
    return {"precision": c["precision"], "recall": c["recall"], "by_origin": c["by_origin"],
            "edges": len(kg.triples()), "false_positive": [list(t) for t in c["false_positive"]],
            "missed_implicit": [list(t) for t in c["missed_implicit"]],
            "questions": [{"id": q["id"], "q": q["q"], "ok": q["ok"], "got": q["got"]} for q in ask(kg)]}


def llm_edges(kg, gold) -> list[dict]:
    rows = kg.all("SELECT e.src, e.prop, e.dst, v.source, v.quote, v.chunk_id FROM edge e JOIN evidence v ON v.edge_id=e.id"
                  " WHERE v.extractor LIKE 'llm%%' ORDER BY v.source, e.prop, e.src")
    rule = {(r["src"], r["prop"], r["dst"]) for r in kg.all(
        "SELECT DISTINCT e.src, e.prop, e.dst FROM edge e JOIN evidence v ON v.edge_id=e.id WHERE v.extractor NOT LIKE 'llm%%'")}
    out = []
    for r in rows:
        t = (r["src"], r["prop"], r["dst"])
        out.append({"triple": list(t), "doc": r["source"], "evidence": r["quote"], "chunk": r["chunk_id"],
                    "in_gold": t in gold.triples, "implicit": t in gold.implicit, "also_by_rule": t in rule})
    return out


def run_llm(llm, *, strategies: tuple[str, ...], qdrant: str | None, embedder: str, gw: dict):
    from etl.pipeline import Config, run
    cfg = Config(root=ROOT / "corpus", register=ROOT / "corpus" / "manifest.yaml", strategies=strategies, embedder=embedder,
                 ocr=None, qdrant=qdrant, groupware=gw, llm=llm, llm_all=True, reset=False, label="p5_graph")
    return run(cfg)


def summary(o: dict) -> str:
    b, a = o["before"], o.get("after")
    L = ["# 5편 그래프: 규칙 추출과 모델 추출", "",
         "| | 엣지 | 정밀도 | 재현율 | 문서에 적힌 관계 | 글에 직접 없는 관계 | 그래프 질문 |", "| --- | --- | --- | --- | --- | --- | --- |"]

    def row(name, s):
        ex, im = s["by_origin"]["content"], s["by_origin"]["implicit"]
        return (f"| {name} | {s['edges']} | {s['precision']} | {s['recall']} | {ex['tp']}/{ex['gold']} | {im['tp']}/{im['gold']} | "
                f"{sum(q['ok'] for q in s['questions'])}/{len(s['questions'])} |")
    L.append(row("규칙만", b))
    if a:
        L.append(row("규칙 + 모델", a))
        m = o["llm"]
        L += ["", f"## 모델 호출 (문서 {m['docs']}개, {m['seconds']}초)", "",
              f"- 모델이 낸 관계 {m['proposed']}개 → 통과 {m['accepted']}개, 걸러짐 {m['rejected']}개", "",
              "| 걸러진 이유 | 수 | 예 |", "| --- | --- | --- |"]
        for why, n, ex in m["rejected_by_reason"]:
            L.append(f"| {why} | {n} | {ex} |")
        L += ["", "## 통과해서 그래프에 들어간 관계", "", "| 관계 | 정답에 있나 | 문서 | 근거 구절 |", "| --- | --- | --- | --- |"]
        for e in m["edges"]:
            mark = "✔ (글에 직접 없는 관계)" if e["implicit"] else "✔" if e["in_gold"] else "✘ 정답에 없음"
            L.append(f"| {' '.join(e['triple'])} | {mark} | {e['doc']} | {(e['evidence'] or '')[:60]} |")
        if m.get("db_rejected"):
            L += ["", "## DB 트리거가 거부한 것", ""] + [f"- {r}" for r in m["db_rejected"]]
        L += ["", "## 그래프 질문", "", "| id | 질문 | 규칙만 | + 모델 |", "| --- | --- | --- | --- |"]
        for qb, qa in zip(b["questions"], a["questions"]):
            L.append(f"| {qb['id']} | {qb['q'][:50]} | {'맞음' if qb['ok'] else '틀림'} | {'맞음' if qa['ok'] else '틀림'} |")
        still = a["missed_implicit"]
        L += ["", f"## 모델도 못 이은 관계 ({len(still)}개)", ""] + [f"- {' '.join(t)}" for t in still]
    else:
        L += ["", "## 그래프 질문", ""] + [f"- {q['id']} {'맞음' if q['ok'] else '틀림'}: {q['q']}" for q in b["questions"]]
        L += ["", f"## 규칙이 못 이은 관계 ({len(b['missed_implicit'])}개, 글에 직접 없는 것)", ""] + [f"- {' '.join(t)}" for t in b["missed_implicit"]]
    return "\n".join(L) + "\n"


def console(o: dict) -> str:
    return summary(o).split("\n## 통과해서")[0].rstrip() + "\n\n(통과한 관계와 질문별 결과는 blog/logs의 md)\n"


def report(kg, gold, before: dict, llm, rep, seconds: float) -> dict:
    after = snapshot(kg, gold)
    edges = llm_edges(kg, gold)
    by = Counter()
    example: dict[str, str] = {}
    for r in llm.rejected:
        why = r["why"].split(" ")[0] if not r["why"].startswith(("근거", "규칙", "JSON")) else r["why"]
        why = {"허용하지": "허용하지 않은 관계", "후보에": "후보에 없는 id"}.get(why, why)
        by[why] += 1
        example.setdefault(why, " ".join(r.get("triple") or []) or r.get("raw", "")[:60])
    proposed = len(llm.rejected) + len({tuple(e["triple"]) for e in edges})
    return {"before": before, "after": after,
            "llm": {"docs": len(llm.prompts), "seconds": round(seconds, 1), "proposed": proposed,
                    "accepted": len({tuple(e["triple"]) for e in edges}), "rejected": len(llm.rejected),
                    "rejected_by_reason": [(k, n, example[k]) for k, n in by.most_common()], "edges": edges,
                    "rejected_all": llm.rejected, "prompts": llm.prompts,
                    "db_rejected": [f"{r.get('edge') or r.get('entity')}: {r['error']}" for r in rep.rejected]}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rules", action="store_true", help="모델을 부르지 않고 지금 그래프만 비교")
    ap.add_argument("--embedder", default="ollama")
    ap.add_argument("--qdrant", default=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"))
    ap.add_argument("--brief", action="store_true")
    a = ap.parse_args()
    import logging
    for n in ("httpx", "httpcore"):
        logging.getLogger(n).setLevel(logging.WARNING)
    from etl.load_pg import DocsStore
    from kg.gold import load_gold
    from kg.store import KG
    from steps.p5_etl import ensure_qdrant, groupware_data, say
    kg, gold = KG(), load_gold()
    had_llm = kg.one("SELECT count(*) n FROM evidence WHERE extractor LIKE 'llm%%'")["n"]
    if had_llm and not a.rules:
        say(f"이미 모델이 이은 근거 {had_llm}개가 있어 먼저 걷어 낸다 (규칙만 있는 상태에서 비교하려고)")
        kg.retract_extractor("llm:kanana")
    before = snapshot(kg, gold)
    say(f"규칙만: 엣지 {before['edges']}, 정밀도 {before['precision']}, 재현율 {before['recall']}")
    out = {"before": before}
    if not a.rules:
        from etl.llm_extract import LLMExtractor
        store = DocsStore()
        strategies = tuple(r["strategy"] for r in store.conn.execute("SELECT DISTINCT strategy FROM chunks ORDER BY 1").fetchall())
        qdrant = a.qdrant if a.qdrant and ensure_qdrant(a.qdrant) else None
        gw, _ = groupware_data()
        llm = LLMExtractor()
        say("문서마다 KANANA에게 관계를 묻는 중 (문서 39개, 몇 분)")
        t0 = time.time()
        rep = run_llm(llm, strategies=strategies, qdrant=qdrant, embedder=a.embedder, gw=gw)
        out = report(kg, gold, before, llm, rep, time.time() - t0)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"p5_graph_{stamp}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (logs / f"p5_graph_{stamp}.md").write_text(summary(out), encoding="utf-8")
    say("남김:", f"p5_graph_{stamp}.json", f"p5_graph_{stamp}.md")
    print(console(out) if a.brief and "after" in out else summary(out))


if __name__ == "__main__":
    main()
