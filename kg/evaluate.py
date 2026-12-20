"""ETL이 만든 그래프를 정답 그래프(kg/gold.yaml)와 비교한다.

    python -m kg.evaluate --schema kg        # DB에 적재된 그래프
    from kg.evaluate import compare; compare(gold, triples)

관계별 정밀도(만든 것 중 맞은 비율)·재현율(정답 중 찾은 비율)을 내고, 정답을 "글에 적힌 관계"와 "읽는 사람이 잇는 관계"로 나눠 따로 센다.
엔티티는 id가 같아야 같은 것으로 본다 — 엔티티 해소가 틀리면(같은 사람에게 id가 둘) 관계도 틀린 것으로 잡힌다.
"""

from __future__ import annotations

import argparse
from collections import defaultdict


def compare(gold, got: set[tuple[str, str, str]], *, symmetric: set[str] = frozenset({"similarTo"})) -> dict:
    def canon(t):
        s, p, o = t
        return (min(s, o), p, max(s, o)) if p in symmetric else t

    G = {canon(t) for t in gold.triples}
    implicit = {canon(t) for t in gold.implicit}
    X = {canon(t) for t in got}
    tp, fp, fn = X & G, X - G, G - X
    by = defaultdict(lambda: {"gold": 0, "got": 0, "tp": 0})
    for t in G:
        by[t[1]]["gold"] += 1
    for t in X:
        by[t[1]]["got"] += 1
    for t in tp:
        by[t[1]]["tp"] += 1
    props = {}
    for p, r in sorted(by.items()):
        props[p] = {**r, "precision": round(r["tp"] / r["got"], 3) if r["got"] else None,
                    "recall": round(r["tp"] / r["gold"], 3) if r["gold"] else None}
    exp = G - implicit

    def origin(t):                       # 정답이 어디서 온 사실인가: 대장(authoredBy/ownedBy), 그룹웨어, 문서 내용
        if t in implicit:
            return "implicit"
        srcs = gold.source.get(t) or gold.source.get((t[2], t[1], t[0]), set())
        if t[1] in ("authoredBy", "ownedBy"):
            return "register"
        if srcs == {"gw"}:
            return "groupware"
        return "content"
    by_origin = defaultdict(lambda: {"gold": 0, "tp": 0})
    for t in G:
        by_origin[origin(t)]["gold"] += 1
        by_origin[origin(t)]["tp"] += t in tp
    origins = {k: {**v, "recall": round(v["tp"] / v["gold"], 3)} for k, v in sorted(by_origin.items())}
    ents_gold, ents_got = set(gold.entities), {x for t in X for x in (t[0], t[2])}
    return {
        "precision": round(len(tp) / len(X), 3) if X else 0.0,
        "recall": round(len(tp) / len(G), 3) if G else 0.0,
        "recall_explicit": round(len(tp & exp) / len(exp), 3) if exp else 0.0,
        "recall_implicit": round(len(tp & implicit) / len(implicit), 3) if implicit else 0.0,
        "gold": len(G), "got": len(X), "tp": len(tp),
        "entity_recall": round(len(ents_gold & ents_got) / len(ents_gold), 3),
        "unknown_entities": sorted(ents_got - ents_gold)[:30],
        "by_prop": props,
        "by_origin": origins,
        "false_positive": sorted(fp),
        "false_negative": sorted(fn),
        "missed_implicit": sorted(fn & implicit),
    }


def main() -> None:
    from kg.gold import load_gold
    from kg.store import KG
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", default="kg")
    ap.add_argument("--extractor", help="이 추출기가 넣은 엣지만 (예: rule%%, llm%%)")
    a = ap.parse_args()
    kg = KG(schema=a.schema)
    if a.extractor:
        got = {(r["src"], r["prop"], r["dst"]) for r in kg.all(
            "SELECT DISTINCT e.src, e.prop, e.dst FROM edge e JOIN evidence v ON v.edge_id=e.id WHERE v.extractor LIKE %s",
            (a.extractor,))}
    else:
        got = kg.triples()
    r = compare(load_gold(), got)
    print(f"정밀도 {r['precision']}  재현율 {r['recall']} (글에 적힌 관계 {r['recall_explicit']}, "
          f"읽는 사람이 잇는 관계 {r['recall_implicit']})  정답 {r['gold']} · 만든 것 {r['got']} · 맞음 {r['tp']}")
    for o, x in r["by_origin"].items():
        print(f"  출처 {o:10} 정답 {x['gold']:3}  찾음 {x['tp']:3}  재현율 {x['recall']}")
    for p, x in r["by_prop"].items():
        print(f"  {p:12} 정답 {x['gold']:3}  만든 것 {x['got']:3}  맞음 {x['tp']:3}  P {x['precision']}  R {x['recall']}")
    print("틀리게 만든 것:", *r["false_positive"][:40], sep="\n  ")
    print("못 찾은 것:", *r["false_negative"][:60], sep="\n  ")


if __name__ == "__main__":
    main()


def ask(kg, path=None) -> list[dict]:
    """kg/questions.yaml의 그래프 질문을 돌려 기대값과 비교한다."""
    import yaml
    from pathlib import Path
    qs = yaml.safe_load((Path(path) if path else Path(__file__).with_name("questions.yaml")).read_text(encoding="utf-8"))
    out = []
    for q in qs:
        rows = [list(r.values())[0] for r in kg.all(q["sql"])]
        ok = rows == q["expect"] if q.get("ordered") else set(rows) == set(q["expect"])
        out.append({"id": q["id"], "q": q["q"], "ok": ok, "got": rows, "expect": q["expect"], "needs": q.get("needs")})
    return out
