r"""5편 (4) 실습: 검색한 조각에서 그래프로 넘어가 관계를 모으고, 조각과 함께 KANANA에게 넘긴다.

    $env:PYTHONIOENCODING="utf-8"
    python steps\p5_graphrag.py look approval:gw-5             # 엔티티 하나의 속성과 앞뒤 관계
    python steps\p5_graphrag.py path incident:INC-1008 incident:INC-1111
    python steps\p5_graphrag.py facts "질문"                    # 시드 → 넓히기 → 글로 바꾼 관계 (모델 없이)
    python steps\p5_graphrag.py ask "질문" --repeat 3           # 조각만 / 관계만 / 조각 + 관계
    python steps\p5_graphrag.py all                             # 골든 질문 전체를 조각만, 조각 + 관계로

시드는 (1) 질문에 이름이 나온 엔티티, (2) 검색한 조각이 근거인 관계의 양 끝, (3) 그 조각의 문서다.
조각 id로 근거를 못 찾으면(정답 그래프에는 조각 id가 없다) 근거 문서가 같은 관계로 찾는다.
--select cross는 관계 문장을 질문과 함께 크로스 인코더로 점수 매겨 고른다. --schema로 다른 그래프를 읽는다.
--select path는 시드 가운데 일어난 일(EVENTS)끼리 잇는 경로를 찾아 경로째로 점수 매겨 고른다.
--style sentence는 관계를 화살표 대신 관계 이름마다 정해 둔 문장 틀(SAY)로 바꾼다.
사람과 팀은 거의 모든 문서에 이어져 있어 시작점으로 넓히지 않는다. DB는 읽기만 한다.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HUBS = {"Person", "Team", "Vendor"}
SKIP = {"authoredBy", "ownedBy", "hasClause"}       # 어느 문서에나 있어 --select cross에서 후보로 넣지 않는 관계
STATUS = {"approved": "승인", "rejected": "반려", "pending": "진행 중", "approve": "승인", "reject": "반려"}
CITE_FACT = " 관계에서 가져온 내용은 [관계 1]처럼 단다."      # 조각만 넣을 때는 지시문에서 뺀다
EVENTS = {"Incident", "Meeting", "Decision", "ActionItem", "Approval", "PurchaseProposal"}      # --select path의 양 끝
BLOCK = HUBS | {"Server", "Service", "Equipment"}                                              # 경로가 지나지 않는 것
NOT_FOUND = '- 자료에 답이 없으면 "자료에서 찾지 못했습니다"라고만 쓴다. 짐작해서 채우지 않는다.\n'    # --no-refusal이면 뺀다
# 관계 이름마다 문장 틀 하나. {s:은}은 앞 엔티티 뒤에 은/는, {o:을}은 뒤 엔티티 뒤에 을/를을 받침에 맞춰 붙인다.
SAY = {
    "actionOf": "{s:은} {o}에서 나왔다.", "affects": "{s:은} {o}에 영향을 주었다.", "approvalOf": "{s}의 대상 문서는 {o:이다}.",
    "assignedTo": "{s}의 담당은 {o:이다}.", "attendee": "{o:은} {s}에 참석했다.", "authoredBy": "{s:은} {o:이} 작성했다.",
    "basedOn": "{s:은} {o:을} 근거로 한다.", "carried": "{s}에 {o:을} 가지고 갔다.", "concerns": "{s:은} {o:을} 대상으로 한다.",
    "decidedIn": "{s:은} {o}에서 정해졌다.", "describes": "{s:은} {o:을} 다룬다.", "drafter": "{s:은} {o:이} 올렸다.",
    "hasClause": "{s}에는 {o:이} 있다.", "heads": "{s:은} {o}의 장이다.", "invitee": "{o:은} {s}에 초대되었다.",
    "ledTo": "{s:은} {o:으로} 이어졌다.", "listedIn": "{s:은} {o}에 실려 있다.", "memberOf": "{s:은} {o} 소속이다.",
    "offeredBy": "{s:은} {o:이} 냈다.", "organizer": "{s:은} {o:이} 열었다.", "ownedBy": "{s:은} {o:이} 관리한다.",
    "partOf": "{s:은} {o}에 속한다.", "records": "{s:은} {o:을} 기록했다.", "references": "{s:은} {o:을} 언급하거나 첨부했다.",
    "reportsOn": "{s:은} {o:을} 보고한 문서다.", "requestedBy": "{s:은} {o:이} 요청했다.", "selects": "{s:은} {o:을} 골랐다.",
    "runsOn": "{s:은} {o}에서 돈다.",
    "similarTo": "{s:은} {o:과} 겉보기에 비슷하다.", "supersedes": "{s:은} 이전 판인 {o:을} 대체했다.", "traveler": "{o:이} {s:을} 갔다.",
}
JOSA = {"은": ("은", "는"), "이": ("이", "가"), "을": ("을", "를"), "과": ("과", "와"), "으로": ("으로", "로"), "이다": ("이다", "다"), "이라는": ("이라는", "라는")}


class Noun(str):
    """문장 틀 안에서 받침에 맞는 조사를 붙이는 글자열. 괄호와 따옴표는 건너뛰고 본다."""

    def __format__(self, josa: str) -> str:
        if not josa:
            return str(self)
        w = str(self).rstrip("'\". ")
        while w != (v := re.sub(r"\([^()]*\)$", "", w).rstrip("'\". ")):
            w = v
        c = w[-1:]
        if "가" <= c <= "힣":
            end = (ord(c) - 0xAC00) % 28
        else:
            end = {"1": 8, "7": 8, "8": 8, "0": 1, "3": 1, "6": 1, "L": 8, "l": 8, "M": 1, "m": 1, "N": 1, "n": 1, "R": 8, "r": 8}.get(c, 0)
        a, b = JOSA[josa]
        return str(self) + (b if not end or (josa == "으로" and end == 8) else a)


PROMPT = """아래 자료만 보고 질문에 답한다.
- 답에 쓴 내용마다 문장 끝에 자료 번호를 [1]처럼 단다. 관계에서 가져온 내용은 [관계 1]처럼 단다.
- 자료에 답이 없으면 "자료에서 찾지 못했습니다"라고만 쓴다. 짐작해서 채우지 않는다.
- 자료끼리 내용이 다르면 날짜가 늦은 자료를 지금 상태로 본다. 기본값과 지금 상태가 다르면 둘 다 적는다.
- 두세 문장으로 짧게 쓴다.

{ctx}

질문: {q}"""


class Graph:
    def __init__(self, kg):
        self.kg = kg
        self.ent = {r["id"]: r for r in kg.all("SELECT id, class, label, attrs FROM entity")}
        self.cls = {r["name"]: r["label"] for r in kg.all("SELECT name, label FROM class")}
        self.prop = {r["name"]: r["label"] for r in kg.all("SELECT name, label FROM property")}
        self.edges = kg.all("SELECT id, src, prop, dst, attrs, extractor FROM edge ORDER BY id")

    def name(self, i: str) -> str:
        e = self.ent[i]
        a = e["attrs"] or {}
        st = STATUS.get(a.get("status"), str(a.get("status") or ""))
        if e["class"] == "Approval" and st and a.get("decided_at"):
            st += f" {str(a['decided_at'])[:10]}"
        return f"{e['label']}({', '.join(x for x in (self.cls[e['class']], self.date(i), st) if x)})"

    def date(self, i: str) -> str:
        a = self.ent[i]["attrs"] or {}
        return next((str(a[k])[:10] for k in ("date", "start", "created_at", "effective") if a.get(k)), "")

    def line(self, e: dict) -> str:
        at = ", ".join(f"{k}={STATUS.get(v, v) if k == 'decision' else v}" for k, v in (e["attrs"] or {}).items() if v not in (None, ""))
        return f"{self.name(e['src'])} -[{self.prop[e['prop']]}]-> {self.name(e['dst'])}" + (f" {{{at}}}" if at else "")

    def noun(self, i: str) -> Noun:
        """문장 안에서 엔티티를 부르는 말. 클래스마다 모양이 하나다."""
        e, d = self.ent[i], self.date(i)
        c, l, cl = e["class"], e["label"], self.cls[e["class"]]
        if c in ("Decision", "ActionItem"):
            q = Noun(f"'{l.rstrip('.')}'")
            return Noun(f"{q:이라는} {cl}")
        if c in ("Incident", "Meeting", "Trip"):
            return Noun(f"{d} {l}".strip() + ("" if l.endswith(cl) else f" {cl}"))
        if c == "Approval":
            return Noun(f"'{l}' 결재")
        if c in ("Person", "Team", "Vendor", "Clause", "Server", "Service", "Equipment", "Offer"):
            return Noun(l)
        st = str((e["attrs"] or {}).get("status") or "")
        return Noun(f"{cl} '{l}'" + (f"({', '.join(x for x in (d, st) if x)})" if d or st else ""))

    def say(self, e: dict) -> str:
        s, o, at = self.noun(e["src"]), self.noun(e["dst"]), e["attrs"] or {}
        if e["prop"] == "approver":
            did = {"승인": "승인했다", "반려": "반려했다"}.get(STATUS.get(at.get("decision"), ""), "")
            if not did:
                return f"{s}의 결재자는 {o:이다}."
            when = f" {str(at['decided_at'])[:10]}에" if at.get("decided_at") else ""
            return f"{o:은} {s:을}{when} {did}." + (f" 의견은 '{at['comment']}'이다." if at.get("comment") else "")
        return SAY[e["prop"]].format(s=s, o=o) if e["prop"] in SAY else self.line(e)

    def status(self, i: str) -> str:
        a = self.ent[i]["attrs"] or {}
        st, d0, d1 = STATUS.get(a.get("status"), ""), str(a.get("created_at") or "")[:10], str(a.get("decided_at") or "")[:10]
        n = self.noun(i)
        if st in ("승인", "반려"):
            return f"{n:은} " + (f"{d0}에 신청되어 " if d0 else "") + (f"{d1}에 " if d1 else "") + f"{st}되었다."
        return f"{n:은} " + (f"{d0}에 신청되어 " if d0 else "") + "아직 진행 중이다."

    def lines(self, facts: list[dict], style: str) -> list[str]:
        """프롬프트에 넣을 관계 글. sentence면 결재가 처음 나오는 관계 앞에 그 결재의 상태 문장을 한 줄 넣는다."""
        if style == "arrow":
            return [self.line(e) for e in facts]
        out, told = [], set()
        for e in facts:
            for i in (e["src"], e["dst"]):
                if self.ent[i]["class"] == "Approval" and i not in told:
                    told.add(i)
                    out.append(self.status(i))
            out.append(self.say(e))
        return out

    def routes(self, seeds: dict, depth: int) -> list[list[dict]]:
        """시드인 일어난 일 두 개를 잇는, 같은 곳을 두 번 지나지 않는 경로 전부 (관계 depth개까지)."""
        ends = {i for i in seeds if self.ent[i]["class"] in EVENTS}
        near: dict[str, list] = {}
        for e in self.edges:
            if e["prop"] not in SKIP and not {self.ent[e["src"]]["class"], self.ent[e["dst"]]["class"]} & BLOCK:
                near.setdefault(e["src"], []).append((e["dst"], e))
                near.setdefault(e["dst"], []).append((e["src"], e))
        out: dict[frozenset, list] = {}

        def walk(at, been, path):
            if path and at in ends:
                out.setdefault(frozenset(x["id"] for x in path), list(path))
            if len(path) < depth:
                for to, e in near.get(at, []):
                    if to not in been:
                        walk(to, been | {to}, path + [e])
        for i in sorted(ends):
            walk(i, {i}, [])
        return list(out.values())

    def seeds(self, q: str, hits: list[dict]) -> dict[str, str]:
        from etl.resolve import norm
        out: dict[str, str] = {}
        nq = norm(q)
        for a in self.kg.all("SELECT entity_id, alias, norm FROM alias WHERE length(norm) >= 3"):
            if a["norm"] in nq:
                out.setdefault(a["entity_id"], f"질문의 '{a['alias']}'")
        for n, h in enumerate(hits, 1):
            if f"doc:{h['doc_id']}" in self.ent:
                out.setdefault(f"doc:{h['doc_id']}", f"조각 [{n}]의 문서")
            sql = "SELECT DISTINCT e.src, e.dst FROM edge e JOIN evidence v ON v.edge_id=e.id WHERE "
            rows, why = self.kg.all(sql + "v.chunk_id=%s", (h["chunk_id"],)), f"조각 [{n}]이 근거인 관계"
            if not rows:
                rows, why = self.kg.all(sql + "v.source=%s", (h["doc_id"],)), f"조각 [{n}]의 문서가 근거인 관계"
            for r in rows:
                for i in (r["src"], r["dst"]):
                    out.setdefault(i, why)
        return out

    def facts(self, q: str, hits: list[dict], hops: int, limit: int, ce=None, style="arrow", path=0) -> tuple[dict, list[dict]]:
        from etl.load_pg import fts_tokens
        seeds = self.seeds(q, hits)
        seen, picked = {i for i in seeds if self.ent[i]["class"] not in HUBS}, {}
        front = set(seen)
        for hop in range(1, hops + 1):
            nxt = set()
            for e in self.edges:
                if e["src"] in front or e["dst"] in front:
                    picked.setdefault(e["id"], (hop, e))
                    nxt |= {i for i in (e["src"], e["dst"]) if self.ent[i]["class"] not in HUBS}
            front = nxt - seen
            seen |= nxt
        self.found, self.paths, text = len(picked), [], self.line if style == "arrow" else self.say
        routes = self.routes(seeds, path) if path else []
        if routes:
            rows = ce.rerank(q, [{"text": " ".join(text(e) for e in r), "route": r} for r in routes], len(routes))
            chosen: dict[int, dict] = {}
            for r in rows:                          # 점수순으로, 합쳐서 limit개를 넘지 않는 경로만 통째로
                new = {e["id"]: e for e in r["route"] if e["id"] not in chosen}
                if new and len(chosen) + len(new) <= limit:
                    chosen |= new
                    self.paths.append({"score": round(r["score"], 4), "edges": [e["id"] for e in r["route"]], "text": r["text"]})
            self.pool, self.scores = len(routes), {}
            self.pool_edges = {e["id"] for r in routes for e in r}
            return seeds, list(chosen.values())     # 경로에서 이어지는 순서 그대로
        if ce:
            pool = [e for _, e in picked.values() if e["prop"] not in SKIP]
            rows = ce.rerank(q, [{"text": text(e), "edge": e} for e in pool], limit) if pool else []
            self.scores = {r["edge"]["id"]: round(r["score"], 4) for r in rows}
            rows = [r["edge"] for r in rows]
        else:
            pool, self.scores = [e for _, e in picked.values()], {}
            qt = set(fts_tokens(q).split())
            rank = sorted(picked.values(), key=lambda x: (-len(qt & set(fts_tokens(self.line(x[1])).split())), x[0], x[1]["id"]))
            rows = [e for _, e in rank[:limit]]
        self.pool, self.pool_edges = len(pool), {e["id"] for e in pool}
        rows.sort(key=lambda e: (max(self.date(e["src"]), self.date(e["dst"])), e["id"]))
        return seeds, rows


def context(g: Graph, info: dict, hits: list[dict], facts: list[str], kind: str, order: str = "날짜순") -> str:
    out = []
    if kind != "facts":
        out.append("자료:\n" + "\n\n".join(f"[{i}] (문서: {info[h['doc_id']][0]}, 날짜: {info[h['doc_id']][1]})\n{h['text']}" for i, h in enumerate(hits, 1)))
    if kind != "chunks":
        out.append(f"관계 ({order}):\n" + "\n".join(f"[관계 {i}] {t}" for i, t in enumerate(facts, 1)))
    return "\n\n".join(out)


KIND = {"chunks": "조각만", "facts": "관계만", "both": "조각 + 관계"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["look", "path", "facts", "ask", "all"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--method", default="hybrid", choices=["hybrid", "hybrid+cross"])
    ap.add_argument("--ce-python")
    ap.add_argument("--schema", default="kg", help="관계를 읽을 kg 스키마 (조각은 늘 docs에서 찾는다)")
    ap.add_argument("--select", default="overlap", choices=["overlap", "cross", "path"], help="관계를 고르는 방법")
    ap.add_argument("--style", default="arrow", choices=["arrow", "sentence"], help="관계를 글로 바꾸는 방법")
    ap.add_argument("--no-refusal", action="store_true", help="지시문에서 '답이 없으면 찾지 못했습니다'를 뺀다")
    ap.add_argument("--kinds", default="", help="chunks,facts,both 가운데 답할 것")
    ap.add_argument("--hops", type=int, default=1)
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--depth", type=int, default=4, help="path 모드와 --select path의 최대 길이")
    ap.add_argument("--repeat", type=int, default=1)
    a = ap.parse_args()
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from kg.store import KG
    g = Graph(KG(schema=a.schema))
    if a.mode == "look":
        i = a.args[0]
        print(g.name(i), json.dumps(g.ent[i]["attrs"], ensure_ascii=False))
        for e in g.edges:
            if i in (e["src"], e["dst"]):
                print("  ", g.line(e), f"<{e['extractor']}>")
        return
    if a.mode == "path":
        for p in g.kg.paths(a.args[0], a.args[1], a.depth):
            print(" / ".join(g.ent[x]["label"] if x in g.ent else f"[{g.prop.get(x, x)}]" for x in p))
        return
    import yaml

    from etl import embed
    from etl.load_pg import DocsStore
    from rag.evaluate import GOLDEN
    from rag.search import Searcher
    from steps.p5_rag import K, CrossEncoder, Methods, doc_info, generate
    qs = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    m = Methods(Searcher(DocsStore(), embed.get("ollama"), "structure", kg=g.kg),
                CrossEncoder(a.ce_python) if "cross" in a.method or a.select != "overlap" else None)
    info, out = doc_info(m), {"args": vars(a), "rows": []}
    todo = qs if a.mode == "all" else [next((x for x in qs if x["id"] == s), {"id": "q", "q": s}) for s in a.args]
    for x in todo:
        q = x["q"]
        hits = m.search(q, a.method, K)
        seeds, facts = g.facts(q, hits, a.hops, a.limit, m.ce if a.select != "overlap" else None, a.style, a.depth if a.select == "path" else 0)
        lines, order = g.lines(facts, a.style), "이어지는 순서" if g.paths else "날짜순"
        row = {"id": x["id"], "q": q, "type": x.get("type"), "expected": x.get("answer"), "chunks": [h["chunk_id"] for h in hits],
               "seeds": seeds, "found": g.found, "pool": g.pool, "scores": [g.scores.get(e["id"]) for e in facts], "facts": [g.line(e) for e in facts], "lines": lines,
               "edges": [[e["src"], e["prop"], e["dst"]] for e in facts], "pool_edges": [[e["src"], e["prop"], e["dst"]] for e in g.edges if e["id"] in g.pool_edges],
               "paths": g.paths, "answers": {}}
        if a.mode != "all":
            print(f"\n질문: {q}\n\n[시드] {len(seeds)}개")
            for i, why in seeds.items():
                print(f"  {g.name(i)}  <- {why}" + ("  (넓히지 않음)" if g.ent[i]["class"] in HUBS else ""))
            print(f"\n[관계] {a.hops}단계 {g.found}개, 후보 {g.pool}개 가운데 {len(g.paths) if g.paths else len(facts)}개 ({a.schema}, {a.select}, {a.style})")
            for p in g.paths:
                print(f"  경로 ({p['score']}, 관계 {len(p['edges'])}개) {p['text']}")
            for n, f in enumerate(lines, 1):
                print(f"  [관계 {n}] {f}" + (f"  ({row['scores'][n - 1]})" if row["scores"][:1] != [None] and a.style == "arrow" else ""))
        if a.mode != "facts":
            for kind in (a.kinds.split(",") if a.kinds else ("chunks", "both") if a.mode == "all" else KIND):
                tpl = PROMPT.replace(CITE_FACT, "") if kind == "chunks" else PROMPT
                tpl = tpl.replace(NOT_FOUND, "") if a.no_refusal else tpl
                got = [generate(tpl.format(ctx=context(g, info, hits, lines, kind, order), q=q)) for _ in range(a.repeat)]
                row["answers"][kind] = got
                if a.mode == "ask":
                    for n, t in enumerate(got, 1):
                        print(f"\n[답: {KIND[kind]}] {n}회\n{t}")
        out["rows"].append(row)
        if a.mode == "all":
            print(x["id"], end=" ", file=sys.stderr, flush=True)
    logs = ROOT / "blog" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    f = logs / f"p5_graphrag_{a.mode}_{todo[0]['id'] if a.mode != 'all' else 'golden'}_{a.schema}_{a.select}{a.limit}{'_sentence' if a.style == 'sentence' else ''}{'_norefusal' if a.no_refusal else ''}_h{a.hops}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    f.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"\n남김: {f.name}")


if __name__ == "__main__":
    main()
