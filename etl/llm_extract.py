"""T(ransform) 5: 그래프 추출 (LLM). 규칙이 못 잇는 관계만 맡긴다: ledTo, similarTo, partOf, basedOn, concerns.

LLM이 그래프를 망치지 않게 네 겹으로 막는다.
  1) 관계 이름은 온톨로지의 것만 (JSON 스키마 enum — Ollama 구조화 출력으로 문법 자체를 제한)
  2) 주어·목적어는 후보 목록의 id만. 후보는 이 문서에서 규칙이 뽑은 엔티티 + 날짜가 가까운 다른 문서·일정·결재
  3) 도메인·레인지 검사 (kg/ontology.py) — DB 트리거가 한 번 더 막는다
  4) 근거(evidence)는 문서 원문에 그대로 있는 구절이어야 한다 (지어낸 근거면 버린다)
걸러진 것도 버린 이유와 함께 남긴다(rejected) → 모델이 무엇을 지어냈는지 나중에 확인할 수 있다.

    llm = LLMExtractor()                         # KANANA (Ollama). 테스트는 generate=가짜 함수
    x = llm.extract(parsed, meta, ctx, rule_extraction)
"""

from __future__ import annotations

import json
import re
from datetime import date

from etl.kg_extract import Extraction
from etl.resolve import norm
from kg.ontology import Ontology, load

PROPS = ["ledTo", "similarTo", "partOf", "basedOn", "concerns"]
WINDOW_DAYS = 40

PROMPT = """너는 사내 문서에서 관계를 찾는 도우미다. 아래 문서를 읽고, 후보 목록에 있는 것들 사이의 관계를 찾아라.

관계 (이 이름만 쓴다):
{relations}

규칙:
- subject와 object는 후보 목록의 id를 그대로 쓴다. 목록에 없는 것은 만들지 않는다.
- evidence에는 문서에서 그 관계를 보여 주는 구절을 한 글자도 바꾸지 말고 옮겨 적는다.
- 문서에 근거가 없으면 triples를 빈 목록으로 둔다. 확실하지 않으면 넣지 않는다.
- ledTo는 "앞의 일 때문에 뒤의 일이 생겼다"이다 (장애 → 회의, 결정 → 품의서·회의·출장, 구매 → 나중의 문제).
- similarTo는 "겉으로 비슷해 보이지만 다른 일"처럼 문서가 두 장애를 견주는 경우다.

후보:
{candidates}

문서 ({doc_id}, {title}):
{text}
"""


def _d(s) -> date | None:
    m = re.search(r"(20\d\d)-(\d\d)-(\d\d)", str(s or ""))
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


class LLMExtractor:
    name = "llm:kanana"

    def __init__(self, generate=None, onto: Ontology | None = None, model: str | None = None, catalog: dict | None = None):
        """generate(prompt, schema) → JSON 글. 없으면 Ollama /api/chat (format=schema).
        catalog: 엔티티 id → {class, label, date} (모든 문서·그룹웨어). 파이프라인이 채운다."""
        self.onto = onto or load()
        self.generate = generate or self._ollama
        self.model = model
        self.catalog = catalog or {}
        self.rejected: list[dict] = []
        self.prompts: list[dict] = []

    def _ollama(self, prompt: str, schema: dict) -> str:
        import httpx
        from common import config
        r = httpx.post(f"{config.OLLAMA_BASE_URL}/api/chat", timeout=600, json={
            "model": self.model or config.LLM_MODEL, "stream": False, "format": schema,
            "messages": [{"role": "user", "content": prompt}],
            "options": {"temperature": 0, "num_ctx": config.LLM_NUM_CTX, "num_predict": 1024}})
        r.raise_for_status()
        return r.json()["message"]["content"]

    def candidates(self, meta, rule_x: Extraction) -> dict[str, dict]:
        """이 문서의 엔티티 + 날짜가 ±WINDOW_DAYS인 다른 일(회의·출장·결재·장애·문서) + 팀."""
        out = {eid: {"class": e["class"], "label": e["label"]} for eid, e in rule_x.entities.items()
               if e["class"] not in ("Clause", "Offer", "Vendor")}
        d0 = _d(meta.date)
        for eid, e in self.catalog.items():
            if eid in out:
                continue
            if e["class"] == "Team":
                out[eid] = e
            elif d0 and (d := _d(e.get("date"))) and abs((d - d0).days) <= WINDOW_DAYS and \
                    e["class"] in ("Meeting", "Trip", "Approval", "Incident", "PurchaseProposal", "Quotation",
                                   "Report", "Guide", "OperationDoc", "Form"):
                out[eid] = e
        for cid in [x for x in self.catalog if x.startswith("clause:")]:
            if cid.split("/")[0][7:] in (meta.doc_id,) or any(cid == e["dst"] for e in rule_x.edges):
                out[cid] = self.catalog[cid]
        return out

    def extract(self, parsed, meta, ctx, rule_x: Extraction) -> Extraction:
        cands = self.candidates(meta, rule_x)
        text = parsed.text()
        prompt = PROMPT.format(relations=self.onto.describe(PROPS),
                               candidates="\n".join(f"- {k} ({v['class']}): {v['label']}" for k, v in cands.items()),
                               doc_id=meta.doc_id, title=meta.title, text=text[:6000])
        raw = self.generate(prompt, self.onto.relation_schema(PROPS))
        self.prompts.append({"doc_id": meta.doc_id, "prompt": prompt, "output": raw})
        x = Extraction(meta.doc_id)
        try:
            triples = json.loads(raw).get("triples", [])
        except (json.JSONDecodeError, AttributeError):
            self.rejected.append({"doc_id": meta.doc_id, "why": "JSON이 아님", "raw": raw[:300]})
            return x
        known = {r["src"] + r["prop"] + r["dst"] for r in rule_x.edges}
        ntext = norm(text)
        for t in triples:
            s, p, o, ev = t.get("subject", ""), t.get("relation", ""), t.get("object", ""), t.get("evidence", "")
            why = None
            if p not in PROPS:
                why = f"허용하지 않은 관계 {p}"
            elif s not in cands or o not in cands:
                why = f"후보에 없는 id {s if s not in cands else o}"
            else:
                try:
                    self.onto.check_edge(s, cands[s]["class"], p, cands[o]["class"])
                except ValueError as e:
                    why = str(e)
            if why is None and (len(norm(ev)) < 4 or norm(ev) not in ntext):
                why = "근거 구절이 문서에 없음"
            if why is None and s + p + o in known:
                why = "규칙이 이미 찾음"
            if why:
                self.rejected.append({"doc_id": meta.doc_id, "triple": [s, p, o], "evidence": ev, "why": why})
                continue
            x.edge(s, p, o, quote=ev, extractor=self.name)
            x.edges[-1]["confidence"] = 0.6
        return x


def catalog_from(extractions: list[Extraction]) -> dict[str, dict]:
    """엔티티 목록과 대표 날짜 (후보를 날짜로 고르기 위해)."""
    out = {}
    for x in extractions:
        for eid, e in x.entities.items():
            a = e["attrs"]
            out[eid] = {"class": e["class"], "label": e["label"],
                        "date": a.get("date") or a.get("start") or a.get("created_at")}
    return out
