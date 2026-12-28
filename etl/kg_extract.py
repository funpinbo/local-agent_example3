"""T(ransform) 4: 그래프 추출 (규칙). 문서 종류마다 구조가 정해진 자리에서 엔티티와 관계를 뽑는다.

규칙이 잘하는 것: 표와 소제목이 정해진 문서(장애 보고서의 개요 표, 회의록의 참석·결정 사항, 견적표의 행, 규정의 조)
규칙이 못 하는 것: 글에 직접 쓰지 않은 연결 ("10월에 산 라이선스" → 그 품의서), 비슷한 장애라는 판단 → etl/llm_extract.py

세 갈래로 나눈다.
  extract_doc(문서 하나)     문서 안에서 끝나는 사실. 근거 원천 = 그 문서 id
  extract_groupware(...)    그룹웨어 API에서 사람·팀·일정·결재. 근거 원천 = gw:users, gw:events, gw:approvals
  extract_cross(전체)        문서끼리·문서와 그룹웨어를 잇는 사실 (새 판, 결재 문서 짝, 회의록 ↔ 일정). 근거 = 주어 쪽 문서
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from etl.clean import kv
from etl.model import Block, DocMeta, Parsed
from etl.resolve import Resolver, clause_refs, doc_refs, is_based_on, norm, servers

DOC_CLASS = {"규정": "Policy", "지침": "Policy", "운영문서": "OperationDoc", "장애보고서": "IncidentReport",
             "회의록": "MeetingMinutes", "견적": "Quotation", "품의서": "PurchaseProposal", "보고서": "Report",
             "신청서": "Form", "서약서": "Form", "안내": "Guide"}
SERVICES = [("GPU 모니터링", "service:GPU모니터링", "GPU 모니터링"), ("모니터링 SaaS", "service:GPU모니터링", "GPU 모니터링"),
            ("문서 검색", "service:문서검색", "사내 문서 검색"), ("게이트웨이", "service:LLM게이트웨이", "로컬 LLM 게이트웨이")]
EXTRACTOR = "rule"
MAKES = re.compile(r"(남긴다|올린다|관리|작성|만든다|정리|고친다)")      # 문서를 만들거나 고치는 할 일·결정만 ledTo


@dataclass
class Extraction:
    source: str
    entities: dict[str, dict] = field(default_factory=dict)     # id → {class, label, attrs, aliases, quote}
    edges: list[dict] = field(default_factory=list)              # {src, prop, dst, attrs, quote, extractor}

    def ent(self, eid: str, cls: str, label: str, attrs: dict | None = None, aliases=(), quote: str | None = None):
        cur = self.entities.get(eid)
        if cur:
            cur["attrs"].update({k: v for k, v in (attrs or {}).items() if v is not None})
            cur["aliases"] = sorted(set(cur["aliases"]) | set(aliases))
            return eid
        self.entities[eid] = {"class": cls, "label": label, "attrs": {k: v for k, v in (attrs or {}).items() if v is not None},
                              "aliases": list(aliases), "quote": quote}
        return eid

    def edge(self, s: str, p: str, o: str, attrs: dict | None = None, quote: str | None = None, extractor: str = EXTRACTOR):
        if s == o or any(e["src"] == s and e["prop"] == p and e["dst"] == o for e in self.edges):
            return
        self.edges.append({"src": s, "prop": p, "dst": o, "attrs": attrs or {}, "quote": (quote or "")[:300],
                           "extractor": extractor})

    def merge(self, other: "Extraction") -> None:
        for eid, e in other.entities.items():
            self.ent(eid, e["class"], e["label"], e["attrs"], e["aliases"], e["quote"])
        for e in other.edges:
            self.edge(e["src"], e["prop"], e["dst"], e["attrs"], e["quote"], e["extractor"])


@dataclass
class Context:
    resolver: Resolver
    known_docs: set[str]
    people: dict[str, tuple[str, str]]          # person id → (이름, 팀)
    titles: dict[str, str] = field(default_factory=dict)     # doc_id → 제목


# ---------------------------------------------------------------- 도움 함수
def fget(fields: dict, name: str) -> str:
    """칸 이름으로 값 찾기. OCR이 칸 이름을 틀리게 읽을 수 있어서("반출 장비" → "te 장비") 끝 낱말이 같으면 받는다."""
    if name in fields:
        return fields[name]
    last = name.split()[-1]
    for k, v in fields.items():
        if k.endswith(last) and SequenceMatcher(None, k, name).ratio() >= 0.5:
            return v
    return ""


def section(p: Parsed, name: str) -> list[Block]:
    """소제목 name(앞부분 일치) 아래 블록들."""
    return [b for b in p.blocks if b.kind != "heading" and b.path and b.path[-1].startswith(name)]


def items(blocks: list[Block]) -> list[str]:
    li = [b.text for b in blocks if b.kind == "list"]
    return li or [b.text for b in blocks if b.kind == "para"]


def iso(date_s: str, time_s: str | None = None) -> str | None:
    m = re.search(r"(20\d\d)-(\d\d)-(\d\d)", date_s or "")
    if not m:
        return None
    t = re.search(r"(\d{1,2}):(\d\d)", time_s if time_s is not None else date_s[m.end():])
    return f"{m.group(0)}T{int(t.group(1)):02d}:{t.group(2)}" if t else m.group(0)


def day(s) -> str | None:
    """2026.10.24, 2026-10-24, 2026/10/24, 2026년 10월 24일 → 2026-10-24. 날짜끼리 견줄 때 쓴다."""
    m = re.search(r"(20\d\d)\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})", str(s or ""))
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None


def mmdd(s: str, year: str) -> str | None:
    m = re.search(r"(\d{1,2})/(\d{1,2})", s)
    return f"{year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else None


def team_id(name: str) -> str:
    return f"team:{name.strip()}"


def mentions(text: str, ctx: Context) -> list[str]:
    """글 속의 사람(이름·별칭·직함만)과 팀 → id 목록. "본부장이" → 한동호."""
    out = []

    def target(end: int) -> bool:                     # "구매팀(윤소라 책임)에 요청": 맡은 사람이 아니라 요청받는 쪽
        return bool(re.match(r"\s*(선임|책임|팀장|사원|본부장)?\s*(\([^)]*\))?\s*\)?\s*(에|에게|께)\s",
                             text[end:end + 24]))

    for pid, (name, team) in ctx.people.items():
        if any(not target(m.end()) for m in re.finditer(re.escape(name), text)):
            out.append(pid)
    for m in re.finditer(r"([A-Za-z가-힣]+팀)", text):
        if (m.group(1) in {t for _, t in ctx.people.values()} or m.group(1) in ("보안팀", "구매팀", "경영지원팀")) \
                and not target(m.end()):
            out.append(team_id(m.group(1)))
    for title in ("본부장", "대표이사"):
        if re.search(title + r"(이|가|은|는|께|에게)", text) and title in ctx.resolver.titles and len(ctx.resolver.titles[title]) == 1:
            out.append(next(iter(ctx.resolver.titles[title])))
    return list(dict.fromkeys(out))


def assets(text: str) -> list[tuple[str, str]]:
    out = [(sid, sid.split(":")[1]) for sid in servers(text)]
    for key, sid, label in SERVICES:
        if key in text and sid not in [o[0] for o in out]:
            out.append((sid, label))
    return out


def add_asset(x: Extraction, sid: str, label: str) -> str:
    cls = "Server" if sid.startswith("server:") else "Service"
    return x.ent(sid, cls, label, {"name": label})


def person_or_new(x: Extraction, text: str, ctx: Context, team: str | None = None) -> str | None:
    pid = ctx.resolver.lookup(text, "person")
    if pid:
        return pid
    text = re.sub(r"^((?:[가-힣] ){1,3}[가-힣])(?=\s|\(|$)", lambda m: m.group(1).replace(" ", ""), text.strip())
    m = re.match(r"\s*([가-힣]{2,4})\s*\(?\s*(인턴|사원|선임|책임|팀장|본부장)?", text)
    if not m:
        return None
    pid = f"person:{m.group(1)}"
    x.ent(pid, "Person", m.group(1), {"name": m.group(1), "title": m.group(2)}, quote=text)
    if team:
        x.ent(team_id(team), "Team", team, {"name": team})
        x.edge(pid, "memberOf", team_id(team), quote=text)
    return pid


# ---------------------------------------------------------------- 문서 하나
def extract_doc(p: Parsed, meta: DocMeta, ctx: Context) -> Extraction:
    x = Extraction(meta.doc_id)
    did = f"doc:{meta.doc_id}"
    cls = DOC_CLASS.get(meta.type or "", "Document")
    x.ent(did, cls, meta.title, {"doc_id": meta.doc_id, "title": meta.title, "date": meta.date,
                                 "version": meta.version, "status": meta.status, "format": p.file.format},
          aliases=[meta.doc_id, meta.title])
    if meta.owner:
        if meta.owner.endswith("팀"):
            oid = x.ent(team_id(meta.owner), "Team", meta.owner, {"name": meta.owner})
        else:
            oid = ctx.resolver.lookup(meta.owner, "person") or person_or_new(x, meta.owner, ctx)
        if oid:
            x.edge(did, "authoredBy", oid, quote=f"작성: {meta.owner}")
    if meta.team:
        x.ent(team_id(meta.team), "Team", meta.team, {"name": meta.team})
        x.edge(did, "ownedBy", team_id(meta.team), quote=f"관리 팀: {meta.team}")

    fields = kv(p)
    rule = RULES.get(cls)
    decision_blocks = set()
    if rule:
        decision_blocks = rule(p, meta, ctx, x, fields) or set()

    # 문서 번호·조항 언급 (결정 사항 안의 조항은 결정의 근거로 이미 넣었으므로 여기서는 문서의 언급으로만)
    own_policy = meta.doc_id if cls == "Policy" else None
    for b in p.blocks:
        text = b.as_text()
        for ref in doc_refs(text, ctx.known_docs):
            if ref != meta.doc_id:
                x.edge(did, "references", f"doc:{ref}", quote=text)
        for pol, n, cctx in clause_refs(text, own_policy):
            if pol == own_policy:
                continue                                   # 같은 규정 안의 다른 조를 부르는 것
            cid = f"clause:{pol}/{n}"
            x.ent(cid, "Clause", f"{pol} 제{n}조", {"number": n})
            based = cls in ("Policy", "PurchaseProposal", "Form") and is_based_on(cctx) and id(b) not in decision_blocks
            x.edge(did, "basedOn" if based else "references", cid, quote=cctx)
    return x


def _policy(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    for b in p.blocks:
        if b.kind == "heading" and (m := re.match(r"제\s*(\d+)\s*조\s*\(?([^)]*)\)?", b.text)):
            n = int(m.group(1))
            cid = x.ent(f"clause:{meta.doc_id}/{n}", "Clause", f"{meta.title} 제{n}조 ({m.group(2).strip()})",
                        {"number": n, "heading": m.group(2).strip()}, aliases=[f"{meta.title} 제{n}조"])
            x.edge(did, "hasClause", cid, quote=b.text)
    _table_assets(p, did, x)


def _table_assets(p, did, x):
    """표의 첫 칸에 서버 이름이 있는 줄 → 문서가 그 서버를 다룬다 (서버별 설정표, 서버 구성표)."""
    for b in p.blocks:
        if b.kind == "table":
            for r in b.rows[1:]:
                if not re.match(r"^\s*[1-3]\s*호기", r[0]):          # 첫 칸이 서버 이름으로 시작하는 줄만
                    continue
                for sid in servers(r[0]):
                    add_asset(x, sid, sid.split(":")[1])
                    x.edge(did, "concerns", sid, quote=" | ".join(r))


def _opsdoc(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    _table_assets(p, did, x)
    for b in p.blocks:
        for m in re.finditer(r"([A-Za-z가-힣]+팀)\s*\(\s*팀장\s*([가-힣]{3})\s*\)", b.text):
            pid = ctx.resolver.lookup(m.group(2), "person")
            if pid:
                x.ent(team_id(m.group(1)), "Team", m.group(1), {"name": m.group(1)})
                x.edge(pid, "heads", team_id(m.group(1)), quote=m.group(0))


def _incident(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    iid = f"incident:{meta.doc_id}"
    grade = re.search(r"(\d)\s*등급", fields.get("등급", ""))
    x.ent(iid, "Incident", re.sub(r"^\[장애 보고\]\s*", "", meta.title),
          {"start": iso(fields.get("발생") or fields.get("발견", "")), "end": iso(fields.get("복구", "")),
           "grade": int(grade.group(1)) if grade else None, "impact": fields.get("영향"),
           "cause": " ".join(b.text for b in section(p, "원인")) or None})
    x.edge(did, "reportsOn", iid, quote=meta.title)
    target = re.sub(r"\(.*?\)", "", fget(fields, "대상"))          # "2호기 (문서 검색·요약)": 괄호는 설명
    found = assets(target) + [(s, s.split(":")[1]) for s in servers(fget(fields, "영향"))]
    for sid, label in dict.fromkeys(found):
        add_asset(x, sid, label)
        x.edge(iid, "affects", sid, quote=f"대상: {fget(fields, '대상')} / 영향: {fget(fields, '영향')}")
    for i, t in enumerate(items(section(p, "재발 방지")), start=1):
        aid = x.ent(f"action:{meta.doc_id}#{i}", "ActionItem", t[:60], {"text": t}, quote=t)
        x.edge(aid, "actionOf", iid, quote=t)
        if MAKES.search(t):
            for ref in doc_refs(t, ctx.known_docs):
                x.edge(aid, "ledTo", f"doc:{ref}", quote=t)


def _minutes(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    when = fields.get("일시", "")
    start = iso(when)
    if not start or "T" not in start:
        return set()
    end_t = re.search(r"~\s*(\d{1,2}:\d\d)", when)
    loc = fields.get("장소") or (re.search(r"\((.*?)\)", when).group(1) if "(" in when else None)
    mid = x.ent(f"meeting:{start}", "Meeting", re.sub(r"\s*회의록.*$", "", meta.title),
                {"title": re.sub(r"\s*회의록.*$", "", meta.title), "start": start,
                 "end": f"{start[:10]}T{end_t.group(1)}" if end_t else None, "location": loc})
    x.edge(did, "records", mid, quote=when)
    for pid in ctx.resolver.people(fields.get("참석", "")):
        x.edge(mid, "attendee", pid, quote=f"참석: {fields.get('참석')}")
    for ref in doc_refs(fields.get("대상", ""), ctx.known_docs):
        if ref.startswith("INC-"):
            x.edge(mid, "concerns", f"incident:{ref}", quote=f"대상: {fields['대상']}")
    used = set()
    blocks = section(p, "결정 사항")
    for i, t in enumerate(items(blocks), start=1):
        dec = x.ent(f"decision:{meta.doc_id}#{i}", "Decision", t[:60], {"text": t}, quote=t)
        x.edge(dec, "decidedIn", mid, quote=t)
        for who in mentions(t, ctx):
            if who.startswith("team:"):
                x.ent(who, "Team", who[5:], {"name": who[5:]})
            x.edge(dec, "assignedTo", who, quote=t)
        if MAKES.search(t):
            for ref in doc_refs(t, ctx.known_docs):
                x.edge(dec, "ledTo", f"doc:{ref}", quote=t)
        for pol, n, _ in clause_refs(t):
            cid = x.ent(f"clause:{pol}/{n}", "Clause", f"{pol} 제{n}조", {"number": n})
            x.edge(dec, "basedOn", cid, quote=t)
        for sid, label in assets(t):
            if sid.startswith("server:") and not re.search(sid.split(":")[1] + r"(와|과) 같은", t):
                add_asset(x, sid, label)
                x.edge(dec, "concerns", sid, quote=t)
    used |= {id(b) for b in blocks}
    year = start[:4]
    for b in section(p, "할 일"):
        if b.kind != "table":
            continue
        head = b.rows[0]
        if not {"담당", "할 일"} <= set(head):
            continue
        for i, r in enumerate(b.rows[1:], start=1):
            row = dict(zip(head, r))
            aid = x.ent(f"action:{meta.doc_id}#{i}", "ActionItem", row["할 일"][:60],
                        {"text": row["할 일"], "due": mmdd(row.get("기한", ""), year)}, quote=" | ".join(r))
            x.edge(aid, "actionOf", mid, quote=" | ".join(r))
            if pid := ctx.resolver.lookup(row["담당"], "person"):
                x.edge(aid, "assignedTo", pid, quote=" | ".join(r))
    return used


def _offers(table: Block, doc_id: str, x: Extraction, listed_in: str) -> list[str]:
    head = table.rows[0]
    if not head or "공급사" not in head[0]:
        return []
    out = []
    for r in table.rows[1:]:
        row = dict(zip(head, r))
        vendor = row[head[0]].strip()
        if not vendor:
            continue
        vid = x.ent(f"vendor:{vendor}", "Vendor", vendor, {"name": vendor})
        amount = next((v for k, v in row.items() if k.startswith("총액")), "")
        lead = re.search(r"(\d+)\s*주", row.get("납기", ""))
        warr = re.search(r"(\d+)\s*년", row.get("무상 보증", ""))
        oid = x.ent(f"offer:{doc_id}/{vendor}", "Offer", f"{vendor} 견적",
                    {"amount": int(re.sub(r"\D", "", amount)) if re.search(r"\d", amount) else None,
                     "lead_weeks": int(lead.group(1)) if lead else None,
                     "warranty_years": int(warr.group(1)) if warr else None, "support": row.get("기술 지원")},
                    quote=" | ".join(r))
        x.edge(oid, "offeredBy", vid, quote=" | ".join(r))
        x.edge(oid, "listedIn", listed_in, quote=" | ".join(r))
        out.append(oid)
        if "선정" in row.get("비고", ""):
            x.edge(listed_in, "selects", oid, quote=" | ".join(r))
    return out


def _quotation(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    for b in p.blocks:
        if b.kind == "para" and (m := re.search(r"요청 부서:\s*([A-Za-z가-힣]+팀)", b.text)):
            x.ent(team_id(m.group(1)), "Team", m.group(1), {"name": m.group(1)})
            x.edge(did, "requestedBy", team_id(m.group(1)), quote=b.text)
        if b.kind == "table":
            _offers(b, meta.doc_id, x, did)


def _proposal(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    drafter_s = fields.get("기안", "")
    if m := re.search(r"([A-Za-z가-힣]+팀)", drafter_s):
        x.ent(team_id(m.group(1)), "Team", m.group(1), {"name": m.group(1)})
        x.edge(did, "requestedBy", team_id(m.group(1)), quote=f"기안: {drafter_s}")
    line = [s.strip() for s in re.split(r"→|->", fields.get("결재선", "")) if s.strip()]
    if line:
        result = fields.get("결재 결과", "")
        status = "approved" if "승인" in result else "rejected" if "반려" in result else None
        aid = x.ent(f"approval:doc-{meta.doc_id}", "Approval", meta.title,
                    {"kind": "구매품의", "title": meta.title, "status": status,
                     "created_at": fields.get("기안일")}, quote=f"결재선: {fields['결재선']}")
        x.edge(aid, "approvalOf", did, quote=f"결재선: {fields['결재선']}")
        if pid := ctx.resolver.lookup(re.sub(r"^[A-Za-z가-힣]+팀\s*", "", drafter_s), "person"):
            x.edge(aid, "drafter", pid, quote=f"기안: {drafter_s}")
        for seq, who in enumerate(line):
            if pid := ctx.resolver.lookup(who, "person"):
                x.edge(aid, "approver", pid, {"seq": seq}, quote=f"결재선: {fields['결재선']}")
    for b in p.blocks:
        if b.kind == "table":
            _offers(b, meta.doc_id, x, did)
    purpose = " ".join(b.as_text() for b in section(p, "목적") + section(p, "구매 내용"))
    for ref in doc_refs(" ".join(b.as_text() for b in section(p, "목적")), ctx.known_docs):
        if ref.startswith("INC-"):
            x.edge(did, "concerns", f"incident:{ref}", quote=purpose)
    for sid, label in assets(purpose):
        add_asset(x, sid, label)
        x.edge(did, "concerns", sid, quote=purpose)


def _report(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    if "출장자" in fields and "일정" in fields:
        when = fields["일정"]
        d = iso(when)
        place = when.split(",")[-1].strip()
        if d:
            tid = x.ent(f"trip:{d[:10]}_{place}", "Trip", f"{place} 출장", {"start": d[:10], "place": place,
                                                                         "purpose": fields.get("목적")})
            x.edge(did, "describes", tid, quote=f"일정: {when}")
            if pid := ctx.resolver.lookup(fields["출장자"], "person"):
                x.edge(tid, "traveler", pid, quote=f"출장자: {fields['출장자']}")


def _form(p, meta, ctx, x, fields):
    did = f"doc:{meta.doc_id}"
    target = fget(fields, "대상 시스템")
    for sid, label in assets(target):
        add_asset(x, sid, label)
        x.edge(did, "concerns", sid, quote=f"대상 시스템: {target}")
    if fget(fields, "성명"):                                 # 서약서: 서약한 사람과 소속
        team = fget(fields, "소속") or None
        pid = person_or_new(x, fget(fields, "성명"), ctx, team=team)
        if pid and team and not any(e["src"] == pid and e["prop"] == "memberOf" for e in x.edges):
            x.ent(team_id(team), "Team", team, {"name": team})
            x.edge(pid, "memberOf", team_id(team), quote=f"소속: {team}")
    if eq := fget(fields, "반출 장비"):
        m = re.search(r"자산\s*번호\s*([A-Z0-9\-]+)", eq)
        name = re.split(r"\s*\d+\s*대|\(", eq)[0].strip()
        if m:
            x.ent(f"equipment:{m.group(1)}", "Equipment", name, {"name": name, "asset_no": m.group(1)}, quote=eq)


RULES = {"Policy": _policy, "OperationDoc": _opsdoc, "IncidentReport": _incident, "MeetingMinutes": _minutes,
         "Quotation": _quotation, "PurchaseProposal": _proposal, "Report": _report, "Form": _form}


# ---------------------------------------------------------------- 그룹웨어
def extract_groupware(users: list[dict], events: list[dict], approvals: list[dict]) -> dict[str, Extraction]:
    xu, xe, xa = Extraction("gw:users"), Extraction("gw:events"), Extraction("gw:approvals")
    for u in users:
        pid = xu.ent(f"person:{u['id']}", "Person", u["name"], {"name": u["name"], "title": u["title"], "user_id": u["id"]},
                     aliases=[u["id"], f"{u['name']} {u['title']}"])
        tid = xu.ent(team_id(u["team"]), "Team", u["team"], {"name": u["team"]})
        xu.edge(pid, "memberOf", tid, quote=f"{u['name']} {u['team']} {u['title']}", extractor="groupware")
        if u["title"] in ("팀장", "본부장"):
            xu.edge(pid, "heads", tid, quote=f"{u['name']} {u['team']} {u['title']}", extractor="groupware")
    for e in events:
        start = str(e["start"])[:16].replace(" ", "T")
        end = str(e["end"])[:16].replace(" ", "T")
        if "(출장)" in e["title"]:
            tid = xe.ent(f"trip:{start[:10]}_{e['location']}", "Trip", e["title"],
                         {"start": start, "end": end, "place": e["location"]})
            xe.edge(tid, "traveler", f"person:{e['organizer']}", quote=e["title"], extractor="groupware")
            continue
        mid = xe.ent(f"meeting:{start}", "Meeting", e["title"],
                     {"title": e["title"], "start": start, "end": end, "location": e["location"]})
        xe.edge(mid, "organizer", f"person:{e['organizer']}", quote=e["title"], extractor="groupware")
        for a in e["attendees"]:
            if a != e["organizer"]:
                xe.edge(mid, "invitee", f"person:{a}", quote=e["title"], extractor="groupware")
    trips = {eid: ent for eid, ent in xe.entities.items() if eid.startswith("trip:")}
    for a in approvals:
        aid = xa.ent(f"approval:gw-{a['id']}", "Approval", a["title"],
                     {"kind": a["kind"], "title": a["title"], "status": a["status"],
                      "created_at": str(a["created_at"])[:16].replace(" ", "T"),
                      "decided_at": str(a["decided_at"])[:16].replace(" ", "T") if a.get("decided_at") else None},
                     aliases=[a["title"]])
        xa.edge(aid, "drafter", f"person:{a['drafter']}", quote=a["title"], extractor="groupware")
        hist = {h["by"]: h for h in a.get("history") or []}
        for seq, who in enumerate(a["line"] or []):
            h = hist.get(who, {})
            xa.edge(aid, "approver", f"person:{who}", {"seq": seq, "decision": h.get("decision"),
                                                       "comment": h.get("comment") or None,
                                                       "decided_at": h.get("at")}, quote=a["title"], extractor="groupware")
        if a["kind"] in ("출장신청", "출장보고"):
            for tid, t in trips.items():
                place = t["attrs"].get("place", "")
                d = t["attrs"]["start"][5:10].lstrip("0").replace("-0", "/").replace("-", "/")
                base = re.sub(r"\s*\(출장\)", "", t["label"])
                if (place and place in a["body"] and d in a["body"]) or base in a["title"]:
                    xa.edge(aid, "concerns", tid, quote=f"{a['title']}: {a['body']}", extractor="groupware")
    return {"gw:users": xu, "gw:events": xe, "gw:approvals": xa}


# ---------------------------------------------------------------- 문서끼리, 문서와 그룹웨어
def extract_cross(docs: list[tuple[Parsed, DocMeta, Extraction]], gw: dict[str, Extraction]) -> dict[str, Extraction]:
    out: dict[str, Extraction] = {}
    by_id = {m.doc_id: (p, m, x) for p, m, x in docs}
    all_ents: dict[str, dict] = {}
    for _, _, x in docs:
        all_ents.update(x.entities)
    for g in gw.values():
        all_ents.update(g.entities)

    def X(doc_id):
        return out.setdefault(doc_id, Extraction(doc_id))

    # 1) 새 판: "제목 (N판)" ↔ 같은 제목의 다른 문서
    for p, m, x in docs:
        if mm := re.match(r"(.*?)\s*\((\d)판\)\s*$", m.title):
            base = mm.group(1).strip()
            for q, n, _ in docs:
                if n.doc_id != m.doc_id and n.title.strip() == base:
                    X(m.doc_id).edge(f"doc:{m.doc_id}", "supersedes", f"doc:{n.doc_id}", quote=m.title)

    # 2) 운영 문서 속 날짜 + 자산 → 그 장애를 다룬다
    incidents = {eid: e for eid, e in all_ents.items() if eid.startswith("incident:")}
    affects = {}
    for _, _, x in docs:
        for e in x.edges:
            if e["prop"] == "affects":
                affects.setdefault(e["src"], set()).add(e["dst"])
    for p, m, x in docs:
        if x.entities.get(f"doc:{m.doc_id}", {}).get("class") != "OperationDoc":
            continue
        for b in p.blocks:
            for d in re.findall(r"20\d\d-\d\d-\d\d", b.text):
                for iid, inc in incidents.items():
                    if (inc["attrs"].get("start") or "")[:10] != d:
                        continue
                    hit = [a for a in affects.get(iid, ()) if a.split(":")[1] in b.text
                           or (a == "service:문서검색" and "검색" in b.text)]
                    if hit:
                        X(m.doc_id).edge(f"doc:{m.doc_id}", "describes", iid, quote=b.text)

    # 3) 결재: 문서에서 읽은 결재(approval:doc-…)·신청서·출장 보고 ↔ 그룹웨어 결재
    gw_appr = gw.get("gw:approvals", Extraction("")).entities
    gw_edges = gw.get("gw:approvals", Extraction("")).edges

    def drafter(aid):
        return next((e["dst"] for e in gw_edges if e["src"] == aid and e["prop"] == "drafter"), None)

    for p, m, x in docs:
        did = f"doc:{m.doc_id}"
        mine = [e for e in x.edges if e["prop"] == "approvalOf"]
        doc_appr = next((x.entities[e["src"]] for e in mine if e["src"].startswith("approval:doc-")), None)
        fields = kv(p)
        author = next((e["dst"] for e in x.edges if e["src"] == did and e["prop"] == "authoredBy"), None)
        when = day((doc_appr or {}).get("attrs", {}).get("created_at") or fields.get("신청일") or m.date)
        for aid, a in gw_appr.items():
            title_hit = SequenceMatcher(None, norm(a["label"]), norm(m.title)).ratio() > 0.8
            same_day = when and day(a["attrs"]["created_at"]) == when
            kind_hit = (a["attrs"]["kind"] == "구매품의" and doc_appr is not None) or \
                       (a["attrs"]["kind"] == "보안예외" and "보안 예외" in m.title)
            if title_hit or (same_day and kind_hit and drafter(aid) in (author, None)):
                X(m.doc_id).edge(aid, "approvalOf", did, quote=f"{a['label']} ({a['attrs']['created_at'][:10]})")
                if doc_appr is not None:          # 같은 결재를 두 번 만들지 않는다: 문서 쪽 결재 엔티티는 버린다
                    x.entities.pop(f"approval:doc-{m.doc_id}", None)
                    x.edges[:] = [e for e in x.edges if e["src"] != f"approval:doc-{m.doc_id}"]
                    doc_appr = None

    # 4) 회의록 안건 속 결재 신청 (날짜 + 종류)
    for p, m, x in docs:
        rec = next((e["dst"] for e in x.edges if e["prop"] == "records"), None)
        if not rec:
            continue
        agenda = " ".join(b.as_text() for b in section(p, "안건"))
        for aid, a in gw_appr.items():
            d = a["attrs"]["created_at"][5:10]
            md = f"{int(d[:2])}/{int(d[3:])}"
            if md in agenda and "예외" in agenda and a["attrs"]["kind"] == "보안예외":
                X(m.doc_id).edge(rec, "concerns", aid, quote=agenda)

    # 5) 신청서의 반출 장소 ↔ 출장, 출장 ↔ 장비
    trips = {eid: e for eid, e in all_ents.items() if eid.startswith("trip:")}
    for p, m, x in docs:
        fields = kv(p)
        place = fget(fields, "반출 장소")
        if not place:
            continue
        for tid, t in trips.items():
            if t["attrs"].get("place") and t["attrs"]["place"] in place:
                X(m.doc_id).edge(f"doc:{m.doc_id}", "concerns", tid, quote=f"반출 장소: {place}")
                for eq in [e for e in x.entities if e.startswith("equipment:")]:
                    X(m.doc_id).edge(tid, "carried", eq, quote=f"반출 장비: {fget(fields, '반출 장비')}")

    # 6) 품의서가 첨부한 견적표에서 고른 공급사
    for p, m, x in docs:
        if x.entities.get(f"doc:{m.doc_id}", {}).get("class") != "PurchaseProposal":
            continue
        text = p.text()
        sel = re.search(r"공급사는\s*([A-Za-z가-힣]+)", text)
        if not sel:
            continue
        for ref in doc_refs(text, set(by_id)):
            q = by_id[ref][2]
            oid = f"offer:{ref}/{sel.group(1)}"
            if oid in q.entities:
                X(m.doc_id).edge(f"doc:{m.doc_id}", "selects", oid, quote=sel.group(0))
    return out
