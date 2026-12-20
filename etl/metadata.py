"""T(ransform) 2: 문서 메타데이터. 먼저 파일만 보고 뽑고(내용·파일 속성·경로), 모자란 칸은 문서 대장으로 채운다.

파일만으로 알 수 있는 것과 없는 것이 갈린다.
  - PDF 규정: 머리글의 "문서번호 POL-SEC · 제3.2판"에서 번호와 판, 부칙의 시행일에서 날짜. 작성자는 파일 어디에도 없다.
  - docx: 개요 표의 기안·작성·신청자, 파일 속성의 작성자. 파일 속성의 만든 날짜는 서식 파일 날짜(2013년)라 믿지 않는다.
  - md 운영 문서: 제목뿐. 문서 번호(OPS-03)는 다른 문서가 부를 때만 나온다 → 문서 대장이 있어야 한다.
문서 대장(register)은 회사가 문서 번호를 매기며 적어 두는 목록이다(문서 관리 규정 제2조). 여기서는 corpus/manifest.yaml.
어느 칸을 어디서 가져왔는지 provenance에 남기고, 파일만으로 뽑은 값의 정확도는 따로 잰다(evaluate_meta).
"""

from __future__ import annotations

import re
from pathlib import Path

from etl.clean import kv
from etl.model import DocMeta, Parsed
from etl.resolve import Resolver, strip_title

TYPE_RULES = [  # 제목·폴더에 이 말이 있으면 이 종류 (위에서부터)
    ("회의록", "회의록"), ("장애 보고", "장애보고서"), ("품의서", "품의서"), ("견적", "견적"), ("서약서", "서약서"),
    ("신청서", "신청서"), ("지침", "지침"), ("규정", "규정"), ("안내", "안내"), ("보고", "보고서"),
]
FOLDER_TYPE = {"llm_server": "운영문서"}
SUFFIX = {"품의서": "P", "견적": "Q"}        # 구매 문서 번호 규칙: PUR-<월일> + P(품의)/Q(견적)
DATE = re.compile(r"(20\d\d)[-.년]\s*(\d{1,2})[-.월]\s*(\d{1,2})")
DATE_KEYS = ["기안일", "신청일", "서약일", "일시", "일정", "발생", "발견", "기간"]
OWNER_KEYS = ["작성", "기안", "신청자", "출장자", "성명"]


def _date(s: str) -> str | None:
    m = DATE.search(s or "")
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None


def from_content(p: Parsed, people: dict[str, tuple[str, str]], resolver: Resolver | None = None) -> DocMeta:
    """people: 사람 id → (이름, 팀). 파일만 보고 뽑는다."""
    prov: dict[str, str] = {}
    heads = [b for b in p.blocks if b.kind == "heading"]
    title = next((b.text for b in heads if b.level == 0), heads[0].text if heads else "")
    if title:                                   # 글이 없으면(OCR 없이 읽은 스캔본) 비워 두고 대장·파일 이름으로 채운다
        prov["title"] = "content"
    fields = kv(p)
    text = p.text()

    dtype = next((t for key, t in TYPE_RULES if key in title), None)
    folder = p.file.path.split("/")[0]
    if dtype is None and folder in FOLDER_TYPE:
        dtype, prov["type"] = FOLDER_TYPE[folder], "path"
    elif dtype:
        prov["type"] = "content"

    doc_id = p.props.get("doc_no")
    if doc_id:
        prov["doc_id"] = "content"
    elif m := re.match(r"^([A-Z]+-\d{4})", Path(p.file.path).name):
        doc_id, prov["doc_id"] = m.group(1) + SUFFIX.get(dtype or "", ""), "path"

    version = p.props.get("version")
    if version:
        prov["version"] = "content"
    elif m := re.search(r"\((\d)판\)", title):
        version, prov["version"] = f"{m.group(1)}.0", "content"

    date = None
    for k in DATE_KEYS:
        if k in fields and (date := _date(fields[k])):
            prov["date"] = "content"
            break
    if not date and (m := re.search(r"작성:.*?\((20\d\d-\d\d-\d\d)\)", text)):
        date, prov["date"] = m.group(1), "content"
    if not date and (m := re.search(r"(20\d\d)년\s*(\d{1,2})월\s*(\d{1,2})일부터 시행", text)):
        date, prov["date"] = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", "content"

    owner = None
    for k in OWNER_KEYS:
        if k in fields:
            owner = _person_name(fields[k], people, resolver)
            if owner:
                prov["owner"] = "content"
                break
    if not owner and (m := re.search(r"작성:\s*(?:\S+팀\s+)?([가-힣]{3})", text)):
        owner, prov["owner"] = m.group(1), "content"
    if not owner and p.props.get("author"):
        owner, prov["owner"] = p.props["author"], "props"

    team = None
    by_name = {n: t for n, t in people.values()}
    if owner in by_name:
        team, prov["team"] = by_name[owner], "content" if prov.get("owner") == "content" else prov.get("owner")
    elif (v := fields.get("신청 부서")):              # 서약서의 "소속"은 서약한 사람의 팀이지 문서를 관리하는 팀이 아니다
        team, prov["team"] = v, "content"

    return DocMeta(doc_id=doc_id or p.file.path, title=title, type=dtype, team=team, owner=owner, date=date,
                   version=version, provenance=prov)


def _person_name(value: str, people: dict, resolver: Resolver | None) -> str | None:
    # "AI플랫폼팀 이재휘 선임", "이재휘 (선임)", "김민재 (인턴)" → 이름
    if resolver:
        for part in re.split(r"\s+(?=[가-힣]{2,4}\s*(?:\(|$|선임|책임|팀장|사원|본부장|인턴))", value):
            pid = resolver.lookup(part, "person")
            if pid and pid in people:
                return people[pid][0]
    m = re.search(r"([가-힣]{3})\s*(?:\(|선임|책임|팀장|사원|본부장|인턴|$)", value.split("팀")[-1] if "팀 " in value else value)
    return strip_title(m.group(1))[0] if m else None


def with_register(meta: DocMeta, reg: dict | None) -> DocMeta:
    """문서 대장(파일 경로로 찾은 한 줄)으로 빈칸을 채운다. 문서 번호는 대장이 기준이다."""
    if not reg:
        return meta
    for f in ("doc_id", "title", "type", "team", "owner", "date", "version"):
        val = reg.get("id" if f == "doc_id" else f)
        if val is None:
            continue
        val = str(val)
        if f == "doc_id":
            if meta.doc_id != val:
                meta.doc_id, meta.provenance["doc_id"] = val, "register"
        elif not getattr(meta, f):
            setattr(meta, f, val)
            meta.provenance[f] = "register"
    if reg.get("status"):
        meta.status = reg["status"]
    return meta


def load_register(path: Path | None) -> dict[str, dict]:
    import yaml
    if not path or not Path(path).exists():
        return {}
    return {d["file"]: d for d in yaml.safe_load(Path(path).read_text(encoding="utf-8"))}


def evaluate_meta(metas: list[DocMeta], register: dict[str, dict], paths: list[str]) -> dict:
    """파일만으로 뽑은 메타데이터를 대장(정답)과 비교. 칸별로 맞음/틀림/못 뽑음."""
    out = {f: {"ok": 0, "wrong": 0, "missing": 0, "wrong_examples": []}
           for f in ("doc_id", "title", "type", "team", "owner", "date", "version")}
    for m, path in zip(metas, paths):
        reg = register.get(path)
        if not reg:
            continue
        for f, r in out.items():
            truth = reg.get("id" if f == "doc_id" else f)
            if truth is None:
                continue
            got = getattr(m, f)
            if got in (None, "") or (f == "doc_id" and got == path):
                r["missing"] += 1
            elif str(got) == str(truth):
                r["ok"] += 1
            else:
                r["wrong"] += 1
                if len(r["wrong_examples"]) < 4:
                    r["wrong_examples"].append(f"{reg['id']}: {got} (정답 {truth})")
    return out
